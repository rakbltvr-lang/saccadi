"""A local Slack: the real slack_sdk client and Socket Mode connection talk to it over HTTP."""

import asyncio
import itertools
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import WSMsgType, web
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    PermissionResultAllow,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
)
from claude_agent_sdk._internal.message_parser import parse_message
from claude_agent_sdk._internal.query import is_host_only_frame
from slack_sdk.web.async_client import AsyncWebClient

from saccadi import app, bridge, config, i18n, login, machine, reports, session, terminal
from saccadi.store import Store

OWNER = "U0OWNER"
RESETS = 4_000_000_000
CALM = machine.Reading(500, 50, 40, 1.0, (60, 10, 1024, 8192), (90, "Charging"))


LOGGED_IN = {"loggedIn": True, "loginExpiresAt": "2999-01-04T12:13:24.298Z", "email": "a@b.c"}
CLAUDE = """#!/bin/sh
cd "$(dirname "$0")"
[ "$*" = "auth status" ] && echo x >> asked && cat status.json
"""


async def until(check: Callable[[], Any], seconds: float = 5.0) -> Any:
    async with asyncio.timeout(seconds):
        while not (found := check()):  # noqa: ASYNC110  (watches many kinds of state)
            await asyncio.sleep(0.01)
    return found


def at_limit() -> AssistantMessage:
    """What Claude Code 2.1.356 says itself when the plan's limit refuses a request."""
    return AssistantMessage(
        [TextBlock("You'and hit your limit")], "<synthetic>", error="rate_limit"
    )


def nothing_to_do(sid: str) -> ResultMessage:
    """The turn after a failed agent once the limit is known: no request, no words, no error."""
    origin: Any = {"kind": "task-notification"}
    return ResultMessage("success", 1, 1, False, 0, sid, result="", origin=origin)


class SlackServer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.scopes = ""  # what the app may do, when Slack tells it
        self.fail: dict[str, str] = {}
        self.bad_blocks: set[str] = set()
        self.may_upload = asyncio.Event()
        self.may_upload.set()
        self.upload_answer = "ok"
        self.may_download = True
        self.drop: dict[str, int] = {}  # connections to break before a method works
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.scheduled: dict[str, dict[str, Any]] = {}  # not posted yet, by id
        self.todos: list[dict[str, Any]] = []
        self.taken: set[str] = set()
        self.acked: dict[str, Any] = {}  # the answer to each envelope
        self.url = ""
        self._ids = itertools.count(1)
        self._socket: web.WebSocketResponse | None = None

    async def api(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        if request.content_type == "application/json":
            data = await request.json()
        else:
            data = {
                k: json.loads(str(v)) if k in ("blocks", "files", "view") else v
                for k, v in (await request.post()).items()
            }
        data = {**request.query, **data}  # the client sends some methods as a query string
        self.calls.append((method, data))
        if any(b.get("type") in self.bad_blocks for b in data.get("blocks") or []):
            return web.json_response({"ok": False, "error": "invalid_blocks"})
        if method in self.fail:
            return web.json_response({"ok": False, "error": self.fail[method]})
        if self.drop.get(method):
            self.drop[method] -= 1
            assert request.transport
            request.transport.close()
        number = next(self._ids)
        extra: dict[str, Any] = {}
        if method == "auth.test":
            extra = {"user_id": "U0BOT", "bot_id": "B0BOT", "team_id": "T0", "user": "bot"}
        elif method == "apps.connections.open":
            extra = {"url": self.url.replace("http", "ws") + "/socket"}
        elif method == "chat.postMessage":
            extra = {"ts": f"{number}.0"}
        elif method == "chat.scheduleMessage":
            self.scheduled[f"Q{number}"] = data
            extra = {"scheduled_message_id": f"Q{number}", "post_at": int(data["post_at"])}
        elif method == "chat.deleteScheduledMessage":
            due = self.scheduled.get(data["scheduled_message_id"], {"post_at": 0})["post_at"]
            if float(due) < time.time() + 60:
                return web.json_response({"ok": False, "error": "invalid_scheduled_message_id"})
            del self.scheduled[data["scheduled_message_id"]]
        elif method == "chat.scheduledMessages.list":
            held = [
                {"id": int(i[1:]), "post_at": int(m["post_at"]), "text": m["text"]}
                for i, m in self.scheduled.items()
                if m["channel"] == data["channel"]
            ]
            page = int(data.get("cursor") or 0)  # one message a page
            after = str(page + 1) if page + 1 < len(held) else ""
            extra["scheduled_messages"] = held[page : page + 1]
            extra["response_metadata"] = {"next_cursor": after}
        elif method == "conversations.create":
            if data["name"] in self.taken:
                return web.json_response({"ok": False, "error": "name_taken"})
            self.taken.add(data["name"])
            extra = {"channel": {"id": f"C{number}"}}
        elif method in ("conversations.history", "conversations.replies"):
            thread = data.get("ts")  # the history leaves replies out, the replies the rest
            written = [
                m
                for m in self.history.get(data["channel"], [])
                if float(m["ts"]) > float(data["oldest"]) and m.get("thread_ts") == thread
            ]
            if not thread:
                every = self.history.get(data["channel"], [])
                latest = {m["thread_ts"]: m["ts"] for m in every if "thread_ts" in m}
                written = [
                    {**m, "latest_reply": latest[m["ts"]]} if m["ts"] in latest else m
                    for m in written
                ]
            page = int(data.get("cursor") or 0)  # one message a page, the newest first
            extra = {"messages": written[::-1][page : page + 1]}
            if page + 1 < len(written):
                extra["response_metadata"] = {"next_cursor": str(page + 1)}
        elif method.startswith("todos."):
            if request.headers["Authorization"] != "Bearer xoxp-test":
                return web.json_response({"ok": False, "error": "not_allowed_token_type"})
            if method == "todos.create":
                self.todos.insert(
                    0, {"id": f"T{number}", "status": "pending", "source_type": "manual", **data}
                )
                extra = {"todo": self.todos[0]}
            elif method == "todos.update":
                [todo] = [t for t in self.todos if t["id"] == data["todo_id"]]
                todo["status"] = data["status"]
                extra = {"todo": todo}
            else:
                held = [t for t in self.todos if t["status"] == data["status"]]
                page = int(data.get("cursor") or 0)  # one a page
                after = str(page + 1) if page + 1 < len(held) else ""
                extra = {
                    "todos": held[page : page + 1],
                    "response_metadata": {"next_cursor": after},
                }
        elif method == "files.getUploadURLExternal":
            extra = {"upload_url": f"{self.url}/upload", "file_id": f"F{number}"}
        elif method == "files.completeUploadExternal":
            extra = {"files": [{"id": "F1"}]}
        elif method == "files.info":
            extra = {"file": {"id": "F1"}}
        about = {"x-oauth-scopes": self.scopes} if self.scopes else {}
        return web.json_response({"ok": True, **extra}, headers=about)

    async def upload(self, request: web.Request) -> web.Response:
        await self.may_upload.wait()
        self.calls.append(("upload", {"content": (await request.read()).decode()}))
        if self.upload_answer == "redirect":
            raise web.HTTPFound("/api/auth.test")
        if self.upload_answer == "garbage":
            assert isinstance(request.transport, asyncio.Transport)
            request.transport.write(b"no HTTP\r\n\r\n")
            request.transport.close()
        return web.Response(text="OK")

    async def download(self, request: web.Request) -> web.Response:
        if not self.may_download:  # what Slack does without the files:read scope
            return web.Response(text="<html>", content_type="text/html")
        assert request.headers["Authorization"] == "Bearer xoxb-test"
        return web.Response(body=b"content", content_type="application/octet-stream")

    async def respond(self, request: web.Request) -> web.Response:
        self.calls.append(("respond", await request.json()))
        return web.Response(text="ok")

    async def socket(self, request: web.Request) -> web.WebSocketResponse:
        self._socket = web.WebSocketResponse()
        await self._socket.prepare(request)
        async for message in self._socket:
            if message.type == WSMsgType.TEXT and message.data.startswith("{"):
                answer = json.loads(message.data)
                self.acked[answer["envelope_id"]] = answer.get("payload")
        return self._socket

    async def send(self, kind: str, payload: dict[str, Any]) -> Any:
        await until(lambda: self._socket)
        assert self._socket
        envelope = f"e{next(self._ids)}"
        await self._socket.send_json(
            {
                "type": kind,
                "envelope_id": envelope,
                "payload": {"team_id": "T0", **payload},
                "accepts_response_payload": False,
            }
        )
        await until(lambda: envelope in self.acked)
        return self.acked[envelope]

    async def say(self, channel: str, text: str, user: str = OWNER, **extra: Any) -> None:
        event = {"type": "message", "channel": channel, "user": user, "text": text}
        event |= {"ts": f"{next(self._ids)}.1", "channel_type": "group", **extra}
        await self.send("events_api", {"type": "event_callback", "event": event})

    def write(self, channel: str, text: str, user: str = OWNER, **extra: Any) -> None:
        """A message that no connection delivers, as while the bridge is away."""
        message = {"type": "message", "user": user, "text": text, "ts": f"{time.time():.6f}"}
        self.history.setdefault(channel, []).append(message | extra)

    async def hang_up(self) -> None:
        assert self._socket
        old, self._socket = self._socket, None
        await old.close()

    async def command(self, channel: str, text: str, user: str = OWNER) -> None:
        await self.send(
            "slash_commands",
            {
                "command": "/cc",
                "text": text,
                "user_id": user,
                "channel_id": channel,
                "trigger_id": "T1",
                "response_url": f"{self.url}/respond",
            },
        )

    async def click(
        self, channel: str | None, action: str, value: str, user: str = OWNER, state: Any = None
    ) -> None:
        await self.send(
            "interactive",
            {
                "type": "block_actions",
                "user": {"id": user},
                "team": {"id": "T0"},
                "trigger_id": "T1",
                **({"channel": {"id": channel}} if channel else {}),
                "response_url": f"{self.url}/respond",
                "state": {"values": state or {}},
                "actions": [{"type": "button", "action_id": action, "value": value}],
            },
        )

    async def submit(
        self, values: dict[str, Any], user: str = OWNER, form: str = "new_session", about: str = ""
    ) -> Any:
        view: dict[str, Any] = {
            "type": "modal",
            "callback_id": form,
            "private_metadata": about,
            "state": {"values": values},
        }
        return await self.send(
            "interactive",
            {"type": "view_submission", "user": {"id": user}, "team": {"id": "T0"}, "view": view},
        )

    async def shortcut(
        self, callback: str, message: dict[str, Any] | None = None, user: str = OWNER
    ) -> None:
        """A global shortcut, or with a message one from the menu of a message."""
        payload: dict[str, Any] = {
            "type": "message_action" if message else "shortcut",
            "callback_id": callback,
            "trigger_id": f"T{next(self._ids)}",
            "user": {"id": user},
            "team": {"id": "T0", "domain": "team"},
        }
        if message:
            payload |= {"channel": {"id": "C0ELSE", "name": "general"}, "message": message}
            payload |= {"message_ts": message["ts"], "response_url": f"{self.url}/respond"}
        await self.send("interactive", payload)

    async def react(self, channel: str, name: str, user: str = OWNER) -> None:
        event: dict[str, Any] = {"type": "reaction_added", "user": user, "reaction": name}
        event |= {"item": {"type": "message", "channel": channel, "ts": "1.0"}}
        await self.send("events_api", {"type": "event_callback", "event": event})

    async def open_home(self, user: str = OWNER) -> None:
        event = {"type": "app_home_opened", "user": user, "channel": "D1", "tab": "home"}
        await self.send("events_api", {"type": "event_callback", "event": event})

    def of(self, method: str, channel: str | None = None) -> list[dict[str, Any]]:
        return [d for m, d in self.calls if m == method and channel in (None, d.get("channel"))]

    def said(self, text: str, channel: str | None = None) -> bool:
        spoken = [*self.of("chat.postMessage", channel), *self.of("chat.update", channel)]
        spoken += self.of("respond") if channel is None else []
        return any(text in json.dumps(d, ensure_ascii=False) for d in spoken)

    def card(self, action: str, channel: str | None = None) -> tuple[str, str] | None:
        """Channel and value of the newest button with this action."""
        for posted in reversed(self.of("chat.postMessage", channel) + self.of("respond")):
            for block in posted.get("blocks") or []:
                elements = block["elements"] if block["type"] == "actions" else []
                for element in [*elements, block.get("accessory", {"action_id": ""})]:
                    if element["action_id"] == action:
                        return posted.get("channel", ""), element["value"]
        return None


class FakeClaude:
    """Stands in for the SDK client: replies by prompt, through the real option callbacks."""

    def __init__(self, options: ClaudeAgentOptions, world: World) -> None:
        self.options = options
        world.options.append(options)
        self.world = world
        self.interrupted = asyncio.Event()
        self.steered = asyncio.Event()
        self.prompt = ""
        self.uuids: list[str] = []
        self._query = self  # where the session looks for unanswered prompts

    async def connect(self) -> None:
        self.world.connected.append((str(self.options.cwd), self.options.resume))
        await self.world.may_connect.wait()

    async def disconnect(self) -> None:
        self.world.disconnected += 1

    async def interrupt(self) -> None:
        self.interrupted.set()

    async def query(self, prompt: AsyncIterator[dict[str, Any]]) -> None:
        async for message in prompt:
            running = bool(self.uuids)
            if message["message"]["content"] == "blocked":  # by a prompt hook
                continue
            self.uuids.append(message["uuid"])
            self.world.prompts.append(message["message"]["content"])
            self.prompt = self.world.prompts[-1].removesuffix(f"\n\n{reports.ASK}")
            if running and self.world.slow_steer:  # a stop comes before it is taken in
                pass
            elif running:  # Claude Code takes it into the running turn
                self.steered.set()
            else:
                self.interrupted.clear()
                self.steered.clear()

    async def receive_frame(self, deadline: float) -> Any:
        """What Claude Code sends between turns; None ends the process."""
        return await self.world.unasked.get()

    async def get_server_info(self) -> dict[str, Any]:
        return {"commands": [{"name": "compact"}, {"name": "e2e"}]}

    async def get_mcp_status(self) -> dict[str, Any]:
        return {"mcpServers": self.world.mcp}

    async def reconnect_mcp_server(self, name: str) -> None:
        self.world.mcp_calls.append((name, "reconnect"))
        if self.world.mcp_error:
            raise Exception(self.world.mcp_error)  # noqa: TRY002  (what the SDK raises)
        self._mcp_state(name, "connected")

    async def toggle_mcp_server(self, name: str, enabled: bool) -> None:
        self.world.mcp_calls.append((name, enabled))
        self._mcp_state(name, "connected" if enabled else "disabled")

    def _mcp_state(self, name: str, status: str) -> None:
        next(s for s in self.world.mcp if s["name"] == name)["status"] = status

    async def rewind_files(self, number: str) -> None:
        if number not in self.world.checkpoints:
            raise RuntimeError("No file checkpoint found")
        self.world.rewound.append(number)

    async def stop_task(self, number: str) -> None:
        self.world.withdrawn.append(number)

    async def _send_control_request(self, request: dict[str, Any], _: float) -> None:
        self.world.withdrawn.append(request["message_uuid"])

    @property
    def unanswered_prompts(self) -> int:
        return len(self.uuids)

    async def receive_response(self) -> AsyncIterator[Any]:
        sid = self.options.resume or f"sid-{len(self.world.connected)}"
        yield SystemMessage("init", {"session_id": sid})
        prompt = self.prompt
        reply: str | None = f"answer: {prompt}"
        spoken = True
        if prompt == "crash":
            raise RuntimeError("process died")
        if prompt == "limit crash":
            yield RateLimitEvent(RateLimitInfo("rejected", resets_at=RESETS), "u", sid)
            raise RuntimeError("process died")
        if prompt == "limit":
            yield RateLimitEvent(RateLimitInfo("rejected", resets_at=RESETS), "u", sid)
            yield self.result(sid, "limit reached", failed=True)
            return
        if prompt == "refused":  # by a limit that was told before
            yield at_limit()
            yield self.result(sid, "limit reached", failed=True)
            return
        if prompt == "limit with agents":  # each agent the limit ends starts a turn of its own
            yield RateLimitEvent(RateLimitInfo("rejected", resets_at=RESETS), "u", sid)
            yield at_limit()
            yield self.result(sid, "limit reached", failed=True)
            yield RateLimitEvent(
                RateLimitInfo("allowed", rate_limit_type="five_hour"), "u", sid
            )  # an agent on another model
            yield SystemMessage("init", {"session_id": sid})
            yield nothing_to_do(sid)
            return
        if prompt == "logged out":  # as Claude Code reports it
            text = "Not logged in · Please run /login"
            yield AssistantMessage([TextBlock(text)], "fake", error="authentication_failed")
            yield self.result(sid, text, failed=True)
            return
        if prompt == "slow tool":
            yield AssistantMessage([ToolUseBlock("t", "Bash", {"command": "make all"})], "fake")
            await self.interrupted.wait()
            reply = None
        if prompt == "watch":  # the test sends what Claude Code does, None ends the turn
            while (message := await self.world.during.get()) is not None:
                yield message
        if prompt == "wait" or self.world.stuck:
            stop, steer = (asyncio.create_task(e.wait()) for e in (self.interrupted, self.steered))
            await asyncio.wait([stop, steer], return_when=asyncio.FIRST_COMPLETED)
            reply = f"answer: {self.prompt}" if self.steered.is_set() else None
            stop.cancel()
            steer.cancel()
        elif prompt.startswith("/"):
            spoken = False  # built-in commands answer only in the result
        elif prompt in self.world.tools:
            tool, data, suggestions = self.world.tools[prompt]
            assert self.options.can_use_tool
            decision = await self.options.can_use_tool(
                tool, data, ToolPermissionContext(suggestions=suggestions)
            )
            self.world.decisions.append(decision)
            reply = "allowed" if isinstance(decision, PermissionResultAllow) else "refused"
        elif prompt.startswith("say "):
            reply = self.world.texts[prompt[4:]]
        if reply and spoken:
            yield AssistantMessage([TextBlock(reply)], "fake")
        yield self.result(sid, reply)
        if prompt == "background":  # the SDK waits for an agent; a stop adds no result
            await self.interrupted.wait()

    def result(self, sid: str, text: str | None, failed: bool = False) -> ResultMessage:
        taken = 1 if self.world.slow_steer else len(self.uuids)
        done, self.uuids = self.uuids[:taken], self.uuids[taken:]
        return ResultMessage("success", 1, 1, failed, 1, sid, result=text, user_message_uuids=done)


class World:
    """A running bridge, the Slack it talks to and the folder it serves."""

    def __init__(self, slack: SlackServer, root: Path) -> None:
        self.slack = slack
        self.root = root
        settings = config.Config("xoxb-test", "xapp-test", OWNER, root, bypass=True)
        self.settings = replace(settings, shell_command=True)  # both are off for a new user
        self.store = Store(root.parent / "bridge.db")
        self.connected: list[tuple[str, str | None]] = []
        self.may_connect = asyncio.Event()
        self.may_connect.set()
        self.lost: set[str] = set()  # sessions whose transcript is gone
        self.disconnected = 0
        self.slow_steer = False
        self.stuck = False  # every turn runs until it is stopped
        self.withdrawn: list[str] = []
        self.agents: list[dict[str, Any]] = []  # what `claude agents --json` reports
        self.past: dict[str, Any] = {}  # conversations stored on this computer
        self.reading = CALM
        self.prompts: list[str] = []
        self.unasked: asyncio.Queue[Any] = asyncio.Queue()
        self.during: asyncio.Queue[Any] = asyncio.Queue()  # messages of the turn "watch"
        self.conversation: list[Any] = []  # what the transcript holds, if not the usual answer
        self.checkpoints: set[str] = set()
        self.rewound: list[str] = []
        self.mcp: list[dict[str, Any]] = []
        self.mcp_calls: list[tuple[str, str | bool]] = []
        self.mcp_error = ""
        self.options: list[ClaudeAgentOptions] = []
        self.decisions: list[Any] = []
        self.tools: dict[str, tuple[str, dict[str, Any], list[Any]]] = {}
        self.texts: dict[str, str] = {}
        self.factory: Any = lambda options: FakeClaude(options, self)
        self.claude = root.parent / "claude"  # the folder of the stand-in for its commands
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        settings = replace(self.settings, projects_root=self.root)
        client = AsyncWebClient(token="xoxb-test", base_url=f"{self.slack.url}/api/")
        self._task = asyncio.create_task(app.serve(settings, self.store, client, self.factory))
        await until(lambda: self.slack._socket or self._task and self._task.done())
        if self._task.done():
            self._task.result()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
            self.slack._socket = None

    async def idle(self, channel: str) -> None:
        """Wait for the end of the turn, which comes a little after it says so."""
        async with asyncio.timeout(5):
            while True:
                self.slack.calls = [c for c in self.slack.calls if c[0] != "respond"]
                await self.slack.command(channel, "status")
                # Not the answer to an earlier command, which may come only now.
                [line] = await until(
                    lambda: [
                        line
                        for answer in self.slack.of("respond")
                        for line in answer["text"].splitlines()
                        if line.startswith(f"<#{channel}> ")
                    ]
                )
                if "idle" in line or "background" in line:
                    return

    async def crash(self) -> None:
        """End as a power cut does: nothing after this moment reaches the disk."""
        disk = sqlite3.connect(":memory:")
        self.store._db.backup(disk)
        await self.stop()
        disk.backup(self.store._db)

    @property
    def main(self) -> str:
        return next(r.channel for r in self.store.open_sessions() if r.kind == "main")

    async def open(self, project: str = "alpha", task: str = "hello") -> str:
        before = {r.channel for r in self.store.open_sessions()}
        await self.slack.command(self.main, f"new {project} {task}")
        return str(
            await until(
                lambda: next(
                    (r.channel for r in self.store.open_sessions() if r.channel not in before), ""
                )
            )
        )


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    i18n.use("en")
    root = tmp_path / "projects"
    for name in ("alpha", "beta", ".hidden"):
        (root / name).mkdir(parents=True)
    slack = SlackServer()
    server = web.Application()
    server.router.add_post("/api/{method}", slack.api)
    server.router.add_get("/api/{method}", slack.api)
    server.router.add_post("/upload", slack.upload)
    server.router.add_get("/files/{name}", slack.download)
    server.router.add_post("/respond", slack.respond)
    server.router.add_get("/socket", slack.socket)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    slack.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    running = World(slack, root)
    running.claude.mkdir()
    (running.claude / "claude").write_text(CLAUDE)
    (running.claude / "claude").chmod(0o755)
    (running.claude / "status.json").write_text(json.dumps(LOGGED_IN))

    def info(sid: str, directory: str | None = None) -> Any:
        return None if sid in running.lost else running.past.get(sid, object())

    async def agents(*command: str, cwd: Path | None = None) -> tuple[int, str]:
        return 0, json.dumps(running.agents)

    async def reading() -> machine.Reading:
        return running.reading

    def words(sid: str) -> Any:
        return running.conversation or [
            SimpleNamespace(
                type="assistant", message={"content": [{"type": "text", "text": "last words"}]}
            )
        ]

    monkeypatch.setattr(session, "get_session_info", info)
    monkeypatch.setattr(bridge, "get_session_info", info)
    monkeypatch.setattr(
        bridge, "fork_session", lambda sid, directory: SimpleNamespace(session_id=f"{sid}-copy")
    )
    # Between turns the fake sends messages; the real Claude Code sends the frames they are made of.
    parse, hidden = parse_message, is_host_only_frame
    monkeypatch.setattr(session, "parse_message", lambda m: parse(m) if isinstance(m, dict) else m)
    monkeypatch.setattr(session, "is_host_only_frame", lambda m: isinstance(m, dict) and hidden(m))
    monkeypatch.setattr(terminal, "HOME", tmp_path / "home")
    monkeypatch.setattr(terminal, "run", agents)
    monkeypatch.setattr(terminal, "list_sessions", lambda *_, **__: list(running.past.values()))
    monkeypatch.setattr(terminal, "get_session_messages", words)
    monkeypatch.setattr(machine, "read", reading)
    monkeypatch.setattr(login, "CLAUDE", str(running.claude / "claude"))
    monkeypatch.setattr(machine.Awake, "COMMAND", ())
    monkeypatch.setattr(bridge, "TICK_SECONDS", 0.02)
    monkeypatch.setattr(bridge, "LOOK_SECONDS", 0.0)
    monkeypatch.setattr(session, "MCP_LOOK_SECONDS", 0.01)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    await running.start()
    yield running
    await running.stop()
    running.store.close()
    await runner.cleanup()
