"""One Slack channel driving one Claude Code session."""

import asyncio
import contextlib
import json
import logging
import math
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    EffortLevel,
    McpServerStatus,
    Message,
    PermissionMode,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    get_session_info,
)
from claude_agent_sdk._internal.message_parser import parse_message
from claude_agent_sdk._internal.query import is_host_only_frame

from saccadi import cards, machine, tools
from saccadi.approvals import Approvals, Decision
from saccadi.chat import Chat
from saccadi.i18n import clock, t
from saccadi.progress import Progress
from saccadi.pulls import URL
from saccadi.store import Row, Store
from saccadi.terminal import Said

log = logging.getLogger(__name__)

IDLE_SECONDS = 30 * 60.0  # then the process is dropped; the next message resumes the session
CLOCK_SECONDS = 30.0  # then the elapsed time is refreshed without a new step
STATUS_SECONDS = 3.0  # Slack asks for at least this much between edits of one message
DONE = "✅ Done"
STOPPED = "⏹️ Stopped."
AT_LIMIT = "⚠️ Cut off by the usage limit"
SIGN_IN = "Sign in on the computer: run `claude auth login` in a terminal there."
LOGGED_OUT = "🔑 The Claude login is not valid. " + SIGN_IN
KEY_REFUSED = "🔑 Anthropic refused the API key. Check ANTHROPIC_API_KEY in the settings file."
NOTIFY_SECONDS = 60.0  # longer work ends with a mention, which reaches the owner's phone
WITHDRAW_SECONDS = 5.0
CHANGES_SECONDS = 5.0  # the notice about finished work waits no longer for git
MCP_SECONDS = 10.0  # for the servers of a new process to appear and connect
MCP_LOOK_SECONDS = 1.0
CONTROL_TRIES = 2  # a new process may replace the one a request went to
LIMIT_MARGIN = 60.0  # start again a little after the plan's limit resets
BYPASS: PermissionMode = "bypassPermissions"
CONTINUE = "The usage limit has reset. Continue the work it interrupted."
INTERRUPTED = (
    "The bridge or the computer restarted and interrupted your work. First check what is already "
    "done (if the task was to restart one of them, that is done), then finish it. What you were "
    "asked:"
)
BY_ITSELF = "(You were going on by yourself after a background job.)"
NO_PLAN = "⏹️ I will not go on after the limit."
IN_LINE = "The session waits in line. Try again when its work has started."
CLOSED = "The session was closed."
RESUMES = " Write again and the session goes on where it was."

ClientFactory = Callable[[ClaudeAgentOptions], ClaudeSDKClient]


async def _listen(client: ClaudeSDKClient) -> Message | None:
    """The next message between turns; None at the end. Safe to cancel.

    receive_messages() can lose a message when it is cancelled. The SDK's reader with a deadline
    takes one only when it can return it, but has no public method.
    """
    query = client._query
    while query and (frame := await query.receive_frame(math.inf)) is not None:
        if not is_host_only_frame(frame) and (message := parse_message(frame)) is not None:
            return message
    return None


class Session:
    def __init__(
        self,
        row: Row,
        options: ClaudeAgentOptions,
        slots: asyncio.Semaphore,
        chat: Chat,
        store: Store,
        approvals: Approvals,
        client_factory: ClientFactory = ClaudeSDKClient,
    ) -> None:
        self.row = row
        self._options = options
        self._options.can_use_tool = self._can_use_tool
        self._slots = slots
        self._chat = chat
        self._store = store
        self._approvals = approvals
        self._client_factory = client_factory
        self._queue: deque[str | Said] = deque()
        self._arrived = asyncio.Event()  # something may be in the queue
        self._given: list[str] = []  # what the running turn was asked
        self._interrupted = store.setting(f"work:{row.channel}", "")  # by the end of the last run
        self._again = False  # the running turn already goes on with interrupted work
        self._taken_up: dict[str, Any] | None = None  # not told to the owner yet
        self._closing = False
        self._client: ClaudeSDKClient | None = None  # the running process, also between turns
        self._active: ClaudeSDKClient | None = None
        self._wakers: set[asyncio.Future[None]] = set()  # wait for a process, not for a turn
        self._asking: set[asyncio.Future[Any]] = set()  # requests the process is answering
        self._settled_by = 0.0  # its MCP servers are not awaited after this
        self._in_line = False  # a message waits for a slot, and with it the worker
        self._busy = False
        self._stopping = False
        self._steering = False  # a turn is running that can take in another message
        self._reconnect = False  # settings changed; the process has to start again
        self._unanswered: list[str] = []
        self._by_itself = False  # Claude goes on without a prompt, such as after a background job
        self.background: dict[str, str] = {}  # commands and agents still running, by id
        self._notes: list[str] = []  # what Claude should know with the next message
        self._extra_args = dict(options.extra_args)
        self.usual_mode: PermissionMode = options.permission_mode or "default"
        self._resume_at = store.setting(f"resume_at:{row.channel}", "")
        self._progress = Progress()
        # When each used-up limit resets, by its kind; Claude Code tells one only when it changes.
        self._limits: dict[str | None, float] = {}
        self._cut_until = 0.0  # the end of the limit that has cut off the present work
        self._planned_for = 0.0  # the same once going on is planned, or the owner stopped that
        self._works = False  # since that plan, such as with another model
        self._logged_out = False
        self.last_prompt = ""
        self._status_ts = ""
        self.turn = ""  # id of the running turn, for the stop button on its status message
        self._answer = ""  # Claude's last one in the running turn
        self.outcome = ""  # how the last turn ended
        self.pulls: list[str] = []  # links in the answers, until the bridge takes them
        self._started = 0.0
        self._before: asyncio.Task[str | None] | None = None  # the repository as work began
        self._worker = asyncio.create_task(self._work(), name=f"session {row.name}")

    @property
    def state(self) -> str:
        if self._approvals.waiting(self.row.channel):
            return t("🔐 waits for you")
        if self._active:
            return t("⏳ working")
        if self._busy and not self._stopping:
            return t("🕒 in line")
        return t("🔄 background job") if self.background else t("💤 idle")

    async def prompt(self, text: str, by_owner: bool = True) -> None:
        """Start a turn, or hand the message to the running one, as the terminal does."""
        if by_owner:  # else a repeat (🔁) or a stopped plan would be about something else
            self.last_prompt = text
            self._planned_for = 0.0
        self._take_up()  # the old work goes first
        if not text.startswith("/"):  # a Claude Code command must stay at the start
            text = "\n\n".join([text, *self._notes])
            self._notes.clear()
        client = self._active if self._steering and not self._stopping else None
        # New settings need a new turn, and a message must not overtake a queued one.
        if client and not self._reconnect and not self._queue:
            self._given.append(text)
            self._record()
            await self._send(client, text)
            await self._say(t("↪️ Handed to the running work."))
            return
        self._put(text)
        if self._busy:
            await self._say(t("🕒 In line, I will look at it after the present work."))

    @property
    def limited(self) -> bool:
        """Whether going on after a limit is planned."""
        mine = (self.row.channel, CONTINUE)
        return any((job.channel, job.prompt) == mine for job in self._store.jobs())

    @property
    def held(self) -> bool:
        """Whether a prompt would only meet the limit, also after the owner stopped the plan."""
        return (self.limited or self._limit() > 0) and not self._works

    @property
    def free(self) -> bool:
        """Whether a prompt would start a turn of its own, at once."""
        return not (self._busy or self._by_itself or self._queue or self._interrupted)

    @property
    def resting(self) -> bool:
        """Whether nothing goes on or will by itself: no work, message or plan is left."""
        mine = [job for job in self._store.jobs() if job.channel == self.row.channel]
        planned = any(not job.repeat_minutes for job in mine)
        return self.free and not (self.background or self._given or planned or self._closing)

    @property
    def last_answer(self) -> str:
        return self._answer

    @property
    def working(self) -> bool:
        return self._busy or self._by_itself or bool(self.background)

    def _record(self, background: bool = True) -> None:
        """Keep the open work on disk, so that restore() can go on with it after any end."""
        if self._closing or self._interrupted:  # what is open then is for the next run or restore()
            return
        started = self._active is not None or self._by_itself  # else it still waits for a slot
        queued = [item for item in self._queue if isinstance(item, str)]
        work = {
            "given": self._given if started else [],
            "queued": queued if started else [*self._given, *queued],
            "again": self._again and started,
            "background": list(self.background.values()) if background else [],
            "status": self._status_ts if started and self._given else "",
        }
        self._store.set_setting(
            f"work:{self.row.channel}",
            json.dumps(work) if self._given or queued or work["background"] else "",
        )

    async def restore(self) -> None:
        """Go on with what the end of the last run interrupted, and tell the owner."""
        self._take_up()
        work, self._taken_up = self._taken_up, None
        if work is None:
            return
        if work["status"]:
            await self._edit_status(t("⚠️ Cut off."), work["status"])
        if work["again"]:
            await self._say(
                t(
                    "<@{owner}> ⚠️ This work was cut off for the second time, so I do not "
                    "start it again by myself. Write to me to go on.",
                    owner=self._chat.owner,
                )
            )
        elif work["given"]:
            await self._say(t("🔁 I was restarted and go on with the work that was cut off."))
        if work["background"]:
            await self._tell_lost(work["background"])

    def _take_up(self) -> None:
        """Queue the interrupted work, once: it may be the cause of the interruption."""
        if not self._interrupted:
            return
        work, self._interrupted = json.loads(self._interrupted), ""
        self._taken_up = work
        given, again = work["given"], work["again"]
        if given and not again:
            self._queue.append("\n\n".join([INTERRUPTED, *given]))
        if again:
            self._queue.extend(given[1:])  # came while it ran, so these are new
        self._queue.extend(work["queued"])
        self._record()
        self._arrived.set()

    def change(self, **settings: str | None) -> None:
        """New model, effort or mode; it applies from the next turn on."""
        self.row = self._store.save(self.row, **settings)
        self._reconnect = True

    def note(self, text: str) -> None:
        """Something the owner did that Claude learns with the next message."""
        self._notes.append(text)

    @property
    def conversation(self) -> tuple[str | None, str]:
        """Its id, and the message it was rewound to when nothing was said since."""
        return self.row.session_id, self._resume_at

    def rewind(self, said: Said) -> bool:
        """Undo a message and what followed; False while there is work, which it would end."""
        self._take_up()
        if self._busy or self._by_itself or self.background or self._queue:
            return False
        self._put(said)
        return True

    async def prompt_once(self, text: str) -> bool:
        """False while the same request still waits or runs."""
        self._take_up()
        if self.has(text):
            return False
        await self.prompt(text)
        return True

    def has(self, text: str) -> bool:
        items = [f"\n\n{item}\n\n" for item in [*self._given, *self._queue]]
        return any(f"\n\n{text}\n\n" in item for item in items)

    async def _process(self) -> ClaudeSDKClient | None:
        """The running process, started without a turn if need be; None while waiting for a slot."""
        while self._client is None:
            if self._closing:
                raise RuntimeError(t(CLOSED))
            if self._in_line:
                return None
            started = asyncio.get_running_loop().create_future()
            self._wakers.add(started)
            self._arrived.set()
            await started
        return self._client

    async def _control[T](self, ask: Callable[[ClaudeSDKClient], Awaitable[T]]) -> T | None:
        """The process's answer to a request that uses no quota; None while waiting for a slot."""
        for _ in range(CONTROL_TRIES):
            client = await self._process()
            if client is None:
                return None
            asking = asyncio.ensure_future(ask(client))
            self._asking.add(asking)
            try:
                await asyncio.wait([asking])
            finally:
                self._asking.discard(asking)
                asking.cancel()
            if not asking.cancelled():  # else _drop() ended the process
                return asking.result()
        raise RuntimeError(t("The session's process changed, try again."))

    async def commands(self) -> list[str] | None:
        """Names of Claude Code's commands and skills here; None while waiting for a slot."""

        async def ask(client: ClaudeSDKClient) -> list[str]:
            info = await client.get_server_info() or {}
            return sorted(c["name"] for c in info.get("commands", []))

        return await self._control(ask)

    async def mcp(self) -> list[McpServerStatus] | None:
        """The MCP servers and their state; None while waiting for a slot."""

        async def ask(client: ClaudeSDKClient) -> list[McpServerStatus]:
            seen = None
            while True:  # a new process lists its servers only bit by bit
                servers = (await client.get_mcp_status())["mcpServers"]
                states = [(server["name"], server["status"]) for server in servers]
                settled = states == seen and all(state != "pending" for _, state in states)
                if (states and settled) or time.monotonic() >= self._settled_by:
                    return servers
                seen = states
                await asyncio.sleep(MCP_LOOK_SECONDS)

        return await self._control(ask)

    async def switch_mcp(self, action: str, name: str) -> None:
        async def switch(client: ClaudeSDKClient) -> bool:
            if action == "mcp_reconnect":
                await client.reconnect_mcp_server(name)
            else:
                await client.toggle_mcp_server(name, action == "mcp_on")
            return True

        if not await self._control(switch):
            raise RuntimeError(t(IN_LINE))

    async def stop_task(self, number: str) -> bool:
        if self._client is None or number not in self.background:
            return False
        await self._client.stop_task(number)
        return True

    async def stop(self) -> bool:
        """Stop the running turn and forget queued messages; False when there was nothing."""
        self._store.audit(self.row.channel, "stop", self.state)
        dropped = len(self._queue) + bool(self._interrupted)
        if self._taken_up:  # restore() must not say that it goes on
            self._taken_up.update(given=[], again=False)
        mine = (self.row.channel, CONTINUE)
        planned = [job.id for job in self._store.jobs() if (job.channel, job.prompt) == mine]
        for number in planned:
            self._store.delete_job(number)
        self._planned_for = self._limit()
        self._interrupted, self.outcome = "", t(STOPPED)
        self._queue.clear()
        self._given.clear()
        self._record()
        if not self._busy and not self._by_itself:
            if planned:
                await self._say(t(NO_PLAN))
            return dropped > 0 or bool(planned)
        self._stopping = True
        self._approvals.cancel(self.row.channel)
        if self._active:
            await self._interrupt(self._active)
        else:  # not started yet, so no turn will report the stop
            await self._say(t(STOPPED))
        if planned:
            await self._say(t(NO_PLAN))
        return True

    async def close(self) -> None:
        self._record(background=False)  # _drop() tells about that
        self._closing = True
        self._worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._worker

    async def _work(self) -> None:
        # The SDK client must be connected and disconnected by the same task: this one.
        try:
            while True:
                item = await self._next()
                if item is None:
                    if not self._asking:  # else one came while _next() ended
                        await self._drop()
                    continue
                self._busy, self._stopping = True, False
                self._cut_until = 0.0
                try:
                    if self._slots.locked():
                        self._in_line = True
                        self._woken()  # they are told so
                        await self._say(
                            t("🕒 Other sessions are working, I start when there is room.")
                        )
                    async with self._slots:
                        self._in_line = False
                        if self._stopping:
                            continue
                        client = await self._start()
                        if self._stopping:
                            continue
                        if isinstance(item, Said):
                            await self._undo(client, item)
                            continue
                        self._active = client
                        await self._turn(client, item)
                        if self._unanswered:  # Claude Code could still run it, unseen
                            await self._drop()
                except Exception as error:
                    log.exception("turn failed in %s", self.row.name)
                    self._active = None
                    await self._drop()
                    reason = cards.escape(str(error)[: cards.REASON_LIMIT])
                    self.outcome = t("⚠️ Error: {why}", why=reason)
                    await self._say(
                        t(
                            "<@{owner}> ⚠️ The session failed: {why}.{more}",
                            owner=self._chat.owner,
                            why=reason,
                            more=t(RESUMES),
                        )
                    )
                    if self._cut_until:  # then going on is planned
                        await self._announce(t("⚠️ Error"))
                finally:
                    self._given = [BY_ITSELF] if self._by_itself else []
                    self._record()
                    self._active = self._client if self._by_itself else None
                    self._steering = False
                    self._busy = False
        finally:
            if self._before:
                self._before.cancel()
            await self._drop()
            self._woken(RuntimeError(t(CLOSED)))

    async def _start(self) -> ClaudeSDKClient:
        """The process with the present settings and conversation. Only the worker calls this."""
        if self._reconnect:
            await self._drop()
            self._reconnect = False
        if self._client is None:
            await self._check_transcript()
            self._configure()
            client = self._client_factory(self._options)
            await client.connect()
            self._client = client
            self._settled_by = time.monotonic() + MCP_SECONDS
        self._woken()
        return self._client

    def _woken(self, error: Exception | None = None) -> None:
        wakers, self._wakers = self._wakers, set()
        for waker in wakers:
            if waker.done():  # cancelled
                continue
            if error:
                waker.set_exception(error)
            else:
                waker.set_result(None)

    async def _next(self) -> str | Said | None:
        """The next message; None when the process is not needed any more or has ended.

        Until it comes, listen: Claude goes on by itself when a background job ends.
        """
        # A message stays in the queue until it is returned, where a stop or close can see it.
        if not self._by_itself:  # else its end still has to be told as a stop
            self._stopping = False
        while self._client is None:
            # First, as a message may have to wait for a slot and this need not.
            if self._wakers:
                try:
                    await self._start()
                except Exception as error:
                    log.exception("%s not woken", self.row.name)
                    self._woken(error)
            elif (item := self._take()) is not None:
                return item
            else:
                await self._arrived.wait()
        client = self._client
        reading = asyncio.create_task(_listen(client))
        waiting = asyncio.create_task(self._arrived.wait())
        try:
            while True:
                await asyncio.wait(
                    {waiting, reading}, timeout=IDLE_SECONDS, return_when=asyncio.FIRST_COMPLETED
                )
                if reading.done():
                    message = reading.result()
                    if message is None:
                        await self._drop()  # a queued message must not go to a dead process
                        return self._take()
                    await self._overhear(client, message)
                    reading = asyncio.create_task(_listen(client))
                elif (item := self._take()) is not None:
                    return item
                elif waiting.done():  # a stop took the message back
                    waiting = asyncio.create_task(self._arrived.wait())
                elif not (self.background or self._by_itself or self._asking):
                    return None
        except Exception:
            log.exception("%s ended between turns", self.row.name)
            await self._drop()
            return self._take()
        finally:
            waiting.cancel()
            reading.cancel()
            await asyncio.gather(waiting, reading, return_exceptions=True)

    def _put(self, item: str | Said) -> None:
        self._queue.append(item)
        self._record()
        self._arrived.set()

    def _take(self) -> str | Said | None:
        if not self._queue:
            self._arrived.clear()
            return None
        item = self._queue.popleft()
        self._given = [item] if isinstance(item, str) else []
        self._again = isinstance(item, str) and item.startswith(INTERRUPTED)
        self._record()
        return item

    async def _overhear(self, client: ClaudeSDKClient, message: Any) -> None:
        """One message of a turn that Claude started by itself."""
        # shortcut: such a turn does not wait for a slot; count it when the quota runs out by it
        # An init opens every turn, some seconds before Claude's first words.
        own = (isinstance(message, SystemMessage) and message.subtype == "init") or (
            isinstance(message, AssistantMessage) and not message.parent_tool_use_id
        )
        if own and not self._by_itself:
            self._look_at_files()
            self._by_itself, self._stopping = True, False
            self._cut_until = 0.0
            self._active = client
            self._started = time.monotonic()
            self._given = [BY_ITSELF]
            self.turn, self._answer = uuid.uuid4().hex, ""
            text = t("🔄 Claude goes on by itself")
            self._status_ts = await self._say(text, self._status(text))
            self._record()
        if isinstance(message, ResultMessage):
            if self._by_itself:
                self._active = None
                outcome = self._judge(message)
                planned = self._finish(outcome)
                await self._edit_status(f"{outcome} · {self._elapsed()}{self._still_running()}")
                again = self._cut_until and outcome != t(DONE) and not planned
                if not again:  # each agent the limit ends comes here
                    await self._announce(outcome, always=True)
        else:
            await self._handle(message)

    async def _undo(self, client: ClaudeSDKClient, said: Said) -> None:
        """Files and conversation as they were before a message; other effects stay."""
        try:
            await client.rewind_files(said.number)
            files = t("The files Claude edited are back to how they were then, too.")
        except Exception as error:
            if "No file checkpoint" not in str(error):  # then nothing is undone
                raise
            files = t("⚠️ There is no copy of the files from then, so they stay as they are.")
        await self._drop()
        if said.before is None:
            self.row = self._store.save(self.row, session_id=None)
        self._set_resume_at(said.before or "")
        self._store.audit(self.row.channel, "rewind", said.number)
        await self._say(
            t(
                "⏪ The conversation is back before this message of yours: "
                "_{title}_\n{files} The effects of commands are not undone.",
                title=cards.escape(said.title),
                files=files,
            )
        )

    def _set_resume_at(self, number: str) -> None:
        self._resume_at = number
        self._store.set_setting(f"resume_at:{self.row.channel}", number)

    def _moved_on(self) -> None:
        """The conversation goes on from where it was rewound to: do not cut it there again."""
        if self._resume_at:
            self._set_resume_at("")

    def _still_running(self) -> str:
        return (
            t(" · 🔄 background jobs: {count}", count=len(self.background))
            if self.background
            else ""
        )

    async def _drop(self) -> None:
        client, self._client = self._client, None
        for asking in self._asking:  # the SDK would leave them without an answer
            asking.cancel()
        lost, self.background = self.background, {}
        if client:
            try:
                await client.disconnect()
            except Exception:
                log.exception("disconnect failed in %s", self.row.name)
        if self._by_itself:
            self._by_itself, self._active, self.turn = False, None, ""
            self.outcome = t("⚠️ Cut off.")
            self._given = [text for text in self._given if text != BY_ITSELF]
            self._record()
            await self._edit_status(t("⚠️ Cut off. · {time}", time=self._elapsed()))
            await self._say(
                t(
                    "<@{owner}> ⚠️ The work Claude went on with was cut off.{more}",
                    owner=self._chat.owner,
                    more=t(RESUMES),
                )
            )
        if lost:
            self._record()
            await self._tell_lost(list(lost.values()))

    async def _tell_lost(self, background: list[str]) -> None:
        names = cards.escape(cards.redact(", ".join(background))[: cards.REASON_LIMIT])
        await self._say(
            t(
                "⚠️ The session's process ended, and its background jobs with it: {names}",
                names=names,
            )
        )

    def _configure(self) -> None:
        self._options.resume = self.row.session_id
        at = {"resume-session-at": self._resume_at} if self._resume_at else {}
        self._options.extra_args = {**self._extra_args, **at}
        self._options.model = self.row.model
        self._options.effort = cast(EffortLevel | None, self.row.effort)
        mode = cast(PermissionMode, self.row.mode or self.usual_mode)
        self._options.permission_mode = mode

    async def _check_transcript(self) -> None:
        """Claude Code deletes old conversations; resuming one would fail on every message."""
        if self.row.session_id and not get_session_info(self.row.session_id, str(self.row.cwd)):
            self.row = self._store.save(self.row, session_id=None)
            self._set_resume_at("")
            await self._say(
                t("ℹ️ The old conversation of this session was not found, a new one starts.")
            )

    async def _say(self, text: str, blocks: list[cards.Block] | None = None) -> str:
        """A notice about the session: losing it (then the result is "") must not stop the work."""
        try:
            return await self._chat.post(self.row.channel, text, blocks)
        except Exception:
            log.exception("notice not posted in %s", self.row.name)
            return ""

    async def _show(self, text: str) -> None:
        """Claude's answer; when Slack refuses it, as a file."""
        if self.row.kind == "project":
            self.pulls += [found[0] for found in URL.finditer(text)]
        try:
            await self._chat.answer(self.row.channel, text)
            return
        except Exception:
            log.exception("answer not posted in %s", self.row.name)
        try:
            await self._chat.upload(self.row.channel, t("answer.md"), text)
        except Exception:
            log.exception("answer not attached in %s", self.row.name)
            await self._say(t("⚠️ An answer of Claude could not be sent to Slack."))

    async def _turn(self, client: ClaudeSDKClient, text: str) -> None:
        self._started = time.monotonic()
        if not self._by_itself:  # else it is still the same work
            self._look_at_files()
        self._progress.start(self.background)
        self._unanswered.clear()
        self._answer = ""
        if self._by_itself:  # still the same work, so its button stops it until it is taken away
            await self._edit_status(
                t("🔄 Your message joined the work Claude went on with"), self._status_ts
            )
        self.turn = uuid.uuid4().hex
        self._status_ts = await self._say(t("⏳ Started"), self._status(t("⏳ Started")))
        self._record()
        progress = asyncio.create_task(self._show_progress())
        outcome = t("⚠️ Cut off.")
        answered = False
        try:
            if self._stopping:
                outcome = t(STOPPED)
                return
            self._steering = True
            await self._send(client, text)
            if self._stopping:
                await self._interrupt(client)
            while self._unanswered:
                heard = False
                async for message in client.receive_response():
                    if isinstance(message, ResultMessage):
                        heard = True
                        outcome = self._judge(message, outcome)
                        if outcome == t(DONE) and message.result and not answered:
                            self._answer = message.result
                            await self._show(message.result)  # built-in commands answer only here
                        answered = False
                    elif await self._handle(message):
                        answered = True
                if self._stopping or not heard or not self._outstanding(client):
                    break
            self._steering = False  # no await since the check: a later message starts a new turn
            if self._unanswered:  # such as one that a prompt hook blocked
                outcome = t(
                    "⚠️ One of your messages was not processed, send it again if you still need it."
                )
            if self._stopping:  # a stop while waiting for a background agent adds no result
                outcome = t(STOPPED)
        except asyncio.CancelledError:
            outcome = t("⏹️ The service or the session was closed.{more}", more=t(RESUMES))
            raise
        finally:
            progress.cancel()
            self._finish(outcome)
            await self._edit_status(f"{outcome} · {self._elapsed()}{self._still_running()}")
        await self._announce(outcome)

    async def _interrupt(self, client: ClaudeSDKClient) -> None:
        """Stop the turn and withdraw messages it has not taken in: they would run after it."""
        await self._withdraw(client)
        await client.interrupt()
        await self._withdraw(client)  # an interrupt can put back one it had just taken in

    async def _withdraw(self, client: ClaudeSDKClient) -> None:
        query = client._query
        if query is None:
            return
        for number in self._unanswered[1:]:
            request = {"subtype": "cancel_async_message", "message_uuid": number}
            try:  # the SDK has no method for it
                await query._send_control_request(request, WITHDRAW_SECONDS)
            except Exception:  # then dropping the process after the turn has to do
                log.exception("message not withdrawn in %s", self.row.name)

    @staticmethod
    def _outstanding(client: ClaudeSDKClient) -> bool:
        """Whether Claude Code still has a prompt to answer; only the SDK's inside knows."""
        query = client._query
        return query is not None and query.unanswered_prompts > 0

    async def _send(self, client: ClaudeSDKClient, text: str) -> None:
        number = str(uuid.uuid4())
        self._unanswered.append(number)

        async def message() -> AsyncIterator[dict[str, Any]]:
            yield {
                "type": "user",
                "message": {"role": "user", "content": text},
                "parent_tool_use_id": None,
                "uuid": number,
            }

        await client.query(message())

    async def _handle(self, message: Any) -> bool:
        """Show one message of the running turn; True when it held an answer."""
        self._progress.hear(message)
        if isinstance(message, SystemMessage) and message.subtype == "init":
            self._remember(str(message.data["session_id"]))
        elif isinstance(message, SystemMessage) and message.subtype == "background_tasks_changed":
            self.background = {t["task_id"]: t["description"] for t in message.data["tasks"]}
            self._record()
        elif isinstance(message, RateLimitEvent):
            limit = message.rate_limit_info
            self._limits.pop(limit.rate_limit_type, None)
            if limit.status == "rejected" and limit.resets_at:
                self._limits[limit.rate_limit_type] = float(limit.resets_at)
                self._works = False
                if self._active:
                    self._cut_off()
        elif isinstance(message, AssistantMessage) and not message.parent_tool_use_id:
            self._moved_on()
            if message.error == "authentication_failed":
                self._logged_out = True  # its text names a command that does not work here
                return False
            if message.error == "rate_limit":
                self._cut_off()
            answered = False
            for block in message.content:
                if isinstance(block, TextBlock) and block.text.strip():
                    self._answer = block.text
                    await self._show(block.text)
                    answered = True
            return answered
        return False

    def _limit(self) -> float:
        """When the last limit now in force resets; 0 without one."""
        return max((at for at in self._limits.values() if at > time.time()), default=0.0)

    def _cut_off(self) -> bool:
        """Whether a known limit is in force; then the present work goes on after it."""
        self._cut_until = self._limit() or self._cut_until
        return bool(self._cut_until)

    def _judge(self, message: ResultMessage, before: str = "") -> str:
        """Note which prompts a result answers and say how the turn ended."""
        self._remember(message.session_id)
        self._moved_on()
        # The end of Claude's own turn answers no prompt that came in meanwhile.
        own = self._by_itself or (message.origin is not None and message.origin["kind"] != "human")
        answers = message.user_message_uuids or ([] if own else self._unanswered[:1])
        self._by_itself = False
        logged_out, self._logged_out = self._logged_out, False
        self._unanswered = [number for number in self._unanswered if number not in answers]
        if self._stopping:
            return t(STOPPED)
        if message.is_error and logged_out:
            self._reconnect = True  # the next message finds a login made meanwhile
            return t(KEY_REFUSED) if self._options.env.get("ANTHROPIC_API_KEY") else t(LOGGED_OUT)
        if message.is_error:
            reason = message.result or "; ".join(message.errors or [message.subtype])
            return t("⚠️ Error: {why}", why=cards.escape(reason[: cards.REASON_LIMIT]))
        if own and message.num_turns == 0:
            # An agent ended, and Claude was not asked about it, as after an error of the limit.
            return t(AT_LIMIT) if self._cut_off() else before or t(DONE)
        self._works = True
        return t(DONE)

    def _finish(self, outcome: str) -> bool:
        """Close the work on disk before Slack hears of it, which may take minutes.

        True when it planned to go on after the limit.
        """
        cut = self._cut_until not in (0.0, self._planned_for) and outcome != t(DONE)
        plan = cut and not (self._stopping or self._closing or self.limited)
        if plan:
            self._planned_for, self._works = self._cut_until, False
            due = self._cut_until + LIMIT_MARGIN
            self._store.add_job(self.row.channel, due, None, CONTINUE)
        self.turn, self.outcome = "", outcome
        self._given = [BY_ITSELF] if self._by_itself else []
        self._record()
        return plan

    async def _announce(self, outcome: str, always: bool = False) -> None:
        """Reach the owner's phone after long work or a problem; go on by itself after a limit."""
        if self._stopping:
            return
        if self._cut_until and outcome != t(DONE) and self.limited:
            when = clock(datetime.fromtimestamp(self._cut_until + LIMIT_MARGIN))
            outcome = t("⏳ The usage limit is reached. I go on by myself on {when}.", when=when)
        elif (
            outcome == t(DONE) and not always and time.monotonic() - self._started < NOTIFY_SECONDS
        ):
            return
        done = outcome == t(DONE)
        if done and (line := cards.first_line(self._answer)):
            outcome = f"{t(DONE)}: {cards.brief(line)}"
        text, blocks = f"<@{self._chat.owner}> {outcome}", None
        try:
            if done and await self._changed_files() and not self._stopping:
                blocks = cards.finished(text, uuid.uuid4().hex)
        finally:  # also when the session closes just now
            await self._say(text, blocks)

    def _look_at_files(self) -> None:
        """Remember the repository's state, beside the work: Claude's first edit takes longer."""
        if self._before:
            self._before.cancel()
        if self.row.kind == "project":
            self._before = asyncio.create_task(machine.git_state(self.row.cwd))

    async def _changed_files(self) -> bool:
        """Whether long work in a project changed its repository; False when git cannot tell."""
        if self._before is None or time.monotonic() - self._started < NOTIFY_SECONDS:
            return False
        try:
            async with asyncio.timeout(CHANGES_SECONDS):
                before, after = await self._before, await machine.git_state(self.row.cwd)
        except Exception:
            log.exception("changes of %s not found", self.row.name)
            return False
        return None not in (before, after) and before != after

    def _remember(self, session_id: str) -> None:
        if session_id != self.row.session_id:
            self.row = self._store.save(self.row, session_id=session_id)

    def _elapsed(self) -> str:
        minutes, seconds = divmod(int(time.monotonic() - self._started), 60)
        return (
            t("{minutes} min {seconds} s", minutes=minutes, seconds=seconds)
            if minutes
            else t("{seconds} s", seconds=seconds)
        )

    async def _show_progress(self) -> None:
        """Keep the status message current, also while one command runs for long."""
        shown, at = "", self._started
        while True:
            await asyncio.sleep(STATUS_SECONDS)
            text = self._progress.text()
            if text != shown or time.monotonic() - at >= CLOCK_SECONDS:
                shown, at = text, time.monotonic()
                await self._edit_status(
                    t("⏳ Working · {time}\n{steps}", time=self._elapsed(), steps=text).strip()
                )

    def _status(self, text: str) -> list[cards.Block]:
        """The status message, with a stop button while its turn runs."""
        blocks = [cards.section(text)]
        if self.turn:
            stop = cards.button(t("⏹️ Stop"), "stop_turn", self.turn)
            blocks.append({"type": "actions", "elements": [stop]})
        return blocks

    async def _edit_status(self, text: str, ts: str = "") -> None:
        # A message of an earlier run has no turn any more.
        blocks = [cards.section(text)] if ts else self._status(text)
        if not (ts := ts or self._status_ts):
            return
        try:
            await self._chat.update(self.row.channel, ts, text, blocks)
        except Exception:  # a lost status line is not worth the turn
            log.exception("status not updated in %s", self.row.name)

    async def _can_use_tool(
        self, tool: str, data: dict[str, Any], context: ToolPermissionContext
    ) -> Decision:
        if self._stopping:
            return PermissionResultDeny(message="The owner stopped this turn.")
        if tools.needs_no_card(tool, data, self.row.cwd):
            return PermissionResultAllow(updated_input=data)
        decision = await self._approvals.ask(self.row.channel, tool, data, context)
        if (
            tool == "ExitPlanMode"
            and isinstance(decision, PermissionResultAllow)
            and self.row.mode in (None, "plan")  # a session set to ask goes on asking
        ):
            self.row = self._store.save(self.row, mode=None)
            decision.updated_permissions = [
                PermissionUpdate("setMode", mode=self.usual_mode, destination="session")
            ]
        return decision
