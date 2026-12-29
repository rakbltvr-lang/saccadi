"""Slack wiring: Socket Mode in, owner-only gate, and the process entry point."""

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from http import HTTPStatus
from importlib.metadata import version
from typing import Any

from claude_agent_sdk import ClaudeSDKClient
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncAck, AsyncApp, AsyncBoltContext, AsyncBoltRequest
from slack_bolt.response import BoltResponse
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_async_handlers import (
    AsyncConnectionErrorRetryHandler,
    AsyncRateLimitErrorRetryHandler,
)
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.web.async_client import AsyncWebClient

from saccadi import bridge as bridges
from saccadi import cards, config, home, i18n, quote, setup
from saccadi.bridge import Bridge, BridgeError
from saccadi.chat import Chat
from saccadi.commands import HELP, Commands
from saccadi.i18n import clock, t
from saccadi.quote import Quote
from saccadi.session import ClientFactory
from saccadi.store import Store

log = logging.getLogger(__name__)

SUBTYPES = {None, "file_share", "thread_broadcast"}  # anything else is not the owner writing
CONNECTION_RETRIES = 8  # with growing waits, about two minutes without internet
GAP_SECONDS = 60.0  # without a sign of life for longer, such as in sleep, messages may be missing
AWAY_SECONDS = 300.0  # an absence the owner is told about
GONE = {"channel_not_found", "is_archived", "not_in_channel"}  # trying again does not help
LOOK_BACK_SECONDS = 3600.0  # further than any message can wait to be read; none is taken twice
QUOTES = 20  # messages kept for forms that are still open
COMMAND = re.compile(r"![a-z][\w:-]*(\s|$)")
REACTION_PROMPTS = {"rocket": "Commit the finished work on a branch, push it and open a PR."}


def build(client: AsyncWebClient, bridge: Bridge, owner: str) -> AsyncApp:
    app = AsyncApp(client=client)
    commands = Commands(bridge)
    # By the trigger that opened the form, as a form carries only 3000 characters itself.
    quotes: dict[str, Quote] = {}

    async def attempt(channel: str, work: Awaitable[Any]) -> None:
        """Run something the owner started without a reply box; tell them when it fails."""
        try:
            await work
        except BridgeError as error:
            await bridge.chat.post(channel, str(error))
        except Exception as error:
            log.exception("request failed")
            await bridge.chat.post(
                channel, t("⚠️ That did not work: {why}", why=cards.escape(str(error)))
            )

    async def show_home() -> None:
        await client.views_publish(user_id=owner, view=await home.view(bridge))

    async def show_form(trigger: str) -> None:
        await client.views_open(trigger_id=trigger, view=home.form(bridge.projects()))

    @app.middleware
    async def owner_only(
        context: AsyncBoltContext, next: Callable[[], Awaitable[None]]
    ) -> BoltResponse | None:
        """The one gate every message, command, click, form and reaction passes."""
        if context.user_id != owner:
            log.warning("ignored a request from %s in %s", context.user_id, context.channel_id)
            return BoltResponse(status=200)
        await next()
        return None

    @app.event("message")
    async def on_message(event: dict[str, Any]) -> None:
        channel = event["channel"]
        if (
            not _from_owner(event)
            or channel not in bridge.sessions
            or not bridge.store.claim(channel, event["ts"])
        ):
            return
        text = cards.from_slack(event.get("text", ""))
        if COMMAND.match(text) and not event.get("files"):
            reply = await answer(channel, text[1:])
            if reply:
                await bridge.chat.post(channel, *reply)
                return
            event = {**event, "text": cards.escape(f"/{text[1:]}")}  # a Claude Code command
        await attempt(channel, bridge.message(event))

    async def answer(channel: str, text: str) -> tuple[str, list[cards.Block] | None] | None:
        try:
            return await commands.run(channel, text)
        except Exception as error:
            log.exception("command failed")
            return t("⚠️ The command failed: {why}", why=cards.escape(str(error))), None

    @app.command("/cc")
    async def on_command(ack: AsyncAck, command: dict[str, Any], respond: Any) -> None:
        await ack()
        text = cards.from_slack(command.get("text", ""))
        if text == "new":
            await show_form(command["trigger_id"])
            return
        reply, blocks = await answer(command["channel_id"], text) or (t(HELP), None)
        sent = await respond(text=cards.redact(reply), blocks=cards.redact(blocks))
        if sent.status_code != HTTPStatus.OK:  # respond() does not raise
            log.error("Slack refused the reply to /cc %s: %s", text, sent.body)
            await respond(
                text=t("⚠️ Slack did not accept the answer. The service log has the details.")
            )

    @app.event("reaction_added")
    async def on_reaction(event: dict[str, Any]) -> None:
        channel = event.get("item", {}).get("channel", "")
        session = bridge.sessions.get(channel)
        if session is None:
            return
        name = event["reaction"]
        if name in ("octagonal_sign", "stop_sign"):
            await attempt(channel, bridge.stop(channel))
        elif name == "repeat" and session.last_prompt:
            await attempt(channel, session.prompt(session.last_prompt))
        elif name == "repeat":
            await bridge.chat.post(
                channel, t("I do not remember a request to repeat, please write it again.")
            )
        elif name in REACTION_PROMPTS:
            await attempt(channel, session.prompt(REACTION_PROMPTS[name]))

    @app.event("app_home_opened")
    async def on_home() -> None:
        await show_home()

    @app.action("refresh")
    async def on_refresh(ack: AsyncAck) -> None:
        await ack()
        await show_home()

    @app.action("new_form")
    async def on_new_form(ack: AsyncAck, body: dict[str, Any]) -> None:
        await ack()
        await show_form(body["trigger_id"])

    @app.view("new_session")
    async def on_new_session(ack: AsyncAck, view: dict[str, Any]) -> None:
        await ack()
        project, task, model = home.read_form(view["state"]["values"])
        main = bridge.main.row.channel

        async def open_session() -> None:
            opened = await bridge.open(project, task, model=model)
            await bridge.chat.post(main, t("Session opened: <#{channel}>", channel=opened))

        await attempt(main, open_session())

    @app.global_shortcut("new_session")
    async def on_new_shortcut(ack: AsyncAck, shortcut: dict[str, Any]) -> None:
        await ack()
        await attempt(bridge.main.row.channel, show_form(shortcut["trigger_id"]))

    @app.message_shortcut("send_to_claude")
    async def on_quote_shortcut(ack: AsyncAck, shortcut: dict[str, Any]) -> None:
        await ack()
        trigger, quoted = shortcut["trigger_id"], quote.read(shortcut)
        quotes[trigger] = quoted
        while len(quotes) > QUOTES:
            del quotes[next(iter(quotes))]
        form = home.quote_form(bridge, quoted, trigger)
        await attempt(bridge.main.row.channel, client.views_open(trigger_id=trigger, view=form))

    @app.view("send_to_claude")
    async def on_quote(ack: AsyncAck, view: dict[str, Any]) -> None:
        values, number = view["state"]["values"], view["private_metadata"]
        channel = values["session"]["session"]["selected_option"]["value"]
        note = values["note"]["note"].get("value") or ""
        problem = None
        if channel not in bridge.sessions:
            problem = t("This session is not open any more, choose another one.")
        elif number not in quotes:
            problem = t(
                "I no longer have this message, or it was already sent. Open the shortcut again."
            )
        if problem:
            await ack(response_action="errors", errors={"session": problem})
            return
        quoted = quotes.pop(number)
        await ack()
        await attempt(bridge.main.row.channel, bridge.hand_quote(channel, quoted, note, number))

    @app.action(re.compile(r"^(approve_once|approve_always|deny|answer|pick-\d+)$"))
    async def on_decision(ack: AsyncAck, body: dict[str, Any], respond: Any) -> None:
        await ack()
        action = body["actions"][0]
        problem = bridge.approvals.click(
            action["action_id"],
            action["value"],
            body["channel"]["id"],
            body.get("state", {}).get("values", {}),
        )
        if problem:
            await respond(text=problem, response_type="ephemeral", replace_original=False)

    @app.action("stop_turn")
    async def on_stop_turn(ack: AsyncAck, body: dict[str, Any], respond: Any) -> None:
        await ack()
        channel, turn = body["channel"]["id"], body["actions"][0]["value"]
        session = bridge.sessions.get(channel)
        if session and session.turn == turn:
            await attempt(channel, bridge.stop(channel))
        else:
            await respond(
                text=t("This work has already ended."),
                response_type="ephemeral",
                replace_original=False,
            )

    @app.action(re.compile("^(take_over|stop_session|close_session)$"))
    async def on_session_button(ack: AsyncAck, body: dict[str, Any]) -> None:
        await ack()
        action, value = body["actions"][0]["action_id"], body["actions"][0]["value"]
        main = bridge.main.row.channel
        # A click in the Home tab has no channel; the answer then goes to the main one.
        channel = body.get("channel", {}).get("id", main)

        async def take_over() -> None:
            opened = await bridge.take_over(value)
            await bridge.chat.post(channel, t("Go on here: <#{channel}>", channel=opened))

        if action == "take_over":
            await attempt(channel, take_over())
        elif action == "stop_session":
            await attempt(channel, bridge.stop(value))
        else:
            await attempt(main, bridge.close(value))
        if "channel" not in body:
            await show_home()

    @app.action(re.compile("^(rewind|stop_task|mcp_reconnect|mcp_on|mcp_off)$"))
    async def on_channel_button(ack: AsyncAck, body: dict[str, Any]) -> None:
        await ack()
        channel, action = body["channel"]["id"], body["actions"][0]
        name, value = action["action_id"], action["value"]
        if name.startswith("mcp_"):
            await attempt(channel, bridge.switch_mcp(channel, name, value))
        else:
            work = bridge.rewind if name == "rewind" else bridge.stop_task
            await attempt(channel, work(channel, value))

    @app.action("show_diff")
    async def on_show_diff(ack: AsyncAck, body: dict[str, Any]) -> None:
        await ack()
        channel = body["channel"]["id"]
        if reply := await answer(channel, "diff"):
            await bridge.chat.post(channel, *reply)

    @app.action("ship")
    async def on_ship(ack: AsyncAck, body: dict[str, Any]) -> None:
        await ack()
        channel, number = body["channel"]["id"], body["actions"][0]["value"]
        await attempt(channel, bridge.ship(channel, number, REACTION_PROMPTS["rocket"]))

    @app.action(re.compile("^(merge_pull|fix_pull)$"))
    async def on_pull(ack: AsyncAck, body: dict[str, Any]) -> None:
        await ack()
        channel, action = body["channel"]["id"], body["actions"][0]
        await attempt(channel, bridge.on_pull(channel, action["action_id"], action["value"]))

    @app.action(re.compile("^(choice|other)$"))
    async def on_form_input(ack: AsyncAck) -> None:
        await ack()  # read from the form's state when the owner presses send

    return app


def _from_owner(event: dict[str, Any]) -> bool:
    return event.get("subtype") in SUBTYPES and not event.get("bot_id")


async def catch_up(app: AsyncApp, bridge: Bridge, since: float) -> None:
    """Take in what the owner wrote while no connection could deliver it."""
    failed: Exception | None = None
    for channel in list(bridge.sessions):
        try:
            await _catch_up_in(channel, app, bridge, since)
        except Exception as error:
            answer = error.response.data if isinstance(error, SlackApiError) else None
            if isinstance(answer, dict) and answer.get("error") in GONE:
                log.warning("missed messages of %s not read: %s", channel, answer["error"])
            else:
                failed = error  # tried again, after the other channels
    if failed:
        raise failed


async def _catch_up_in(channel: str, app: AsyncApp, bridge: Bridge, since: float) -> None:
    missed = [
        m
        for m in await bridge.chat.written_since(channel, since)
        if m.get("user") == bridge.chat.owner
        and _from_owner(m)
        and not bridge.store.claimed(channel, m["ts"])
    ]
    if missed:
        await bridge.tell(
            channel,
            t("📨 Messages you wrote while I was away, now received: {count}", count=len(missed)),
        )
    for message in missed:
        text = message.get("text", "")
        if text.startswith("!sh ") and time.time() - float(message["ts"]) > AWAY_SECONDS:
            # Nobody looks at the present state first, as Claude would.
            if bridge.store.claim(channel, message["ts"]):  # first, or a late delivery runs it
                await bridge.tell(
                    channel,
                    t(
                        "⏭️ Not run because it is old, write it again if you still need "
                        "it: {command}",
                        command=text,
                    ),
                )
            continue
        # Through the same gate as a delivered one.
        event = {**message, "type": "message", "channel": channel}
        body = {"type": "event_callback", "event": event}
        await app.async_dispatch(AsyncBoltRequest(mode="socket_mode", body=body))


async def stay_reachable(app: AsyncApp, bridge: Bridge, connection: SocketModeClient) -> None:
    """After every new connection and every pause of this computer, look for missed messages."""
    caught_up = None
    while True:
        try:
            now, current = time.time(), connection.current_session
            reached = float(bridge.store.setting("reached", str(now)))
            if await connection.is_connected():
                if current is not caught_up or now - reached > GAP_SECONDS:
                    await catch_up(app, bridge, reached - LOOK_BACK_SECONDS)
                    caught_up = current
                    if now - reached > AWAY_SECONDS:
                        await bridge.tell(
                            bridge.main.row.channel,
                            t(
                                "🟢 I am back. I could not be reached between {since} and "
                                "{until} (off, asleep or offline).",
                                since=clock(datetime.fromtimestamp(reached)),
                                until=clock(datetime.fromtimestamp(now)),
                            ),
                        )
                bridge.store.set_setting("reached", str(now))
        except Exception:
            log.exception("missed messages not read")  # tried again from the same time
        await asyncio.sleep(bridges.TICK_SECONDS)


async def serve(
    settings: config.Config,
    store: Store,
    client: AsyncWebClient,
    client_factory: ClientFactory = ClaudeSDKClient,
) -> None:
    client.retry_handlers += [
        AsyncRateLimitErrorRetryHandler(max_retry_count=3),
        AsyncConnectionErrorRetryHandler(max_retry_count=CONNECTION_RETRIES),
    ]
    bridge = Bridge(Chat(client, settings.owner), store, settings, client_factory)
    app = build(client, bridge, settings.owner)
    handler = AsyncSocketModeHandler(app, settings.app_token)
    timed: list[asyncio.Task[None]] = []
    try:
        await bridge.start()
        await handler.client.connect()  # type: ignore[no-untyped-call]
        log.info("connected to Slack with %d sessions", len(bridge.sessions))
        timed = [asyncio.create_task(bridge.guard_silence())]  # restored work can start at once
        await bridge.restore()  # with a connection, as the work and its notices need one
        timed += [
            asyncio.create_task(bridge.tick()),
            asyncio.create_task(bridge.pulls.follow(bridges.TICK_SECONDS)),
            asyncio.create_task(stay_reachable(app, bridge, handler.client)),
        ]
        await asyncio.Event().wait()
    finally:
        for task in timed:
            task.cancel()
        await asyncio.gather(*timed, return_exceptions=True)
        await handler.client.close()  # type: ignore[no-untyped-call]
        await bridge.shutdown()


async def _run(settings: config.Config) -> None:
    task = asyncio.current_task()
    assert task is not None  # noqa: S101  (asyncio.run always gives one)
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    config.STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    store = Store(config.STATE_DIR / "bridge.db")
    client = AsyncWebClient(token=settings.bot_token)
    try:
        await setup.check_slack(client, settings)
        await serve(settings, store, client)
    except asyncio.CancelledError:
        log.info("stopped")
    finally:
        store.close()


def _start() -> None:
    settings = config.load()
    config.check_programs()
    if os.environ.pop("ANTHROPIC_API_KEY", "") and not settings.api_key:
        # A key set for something else must not be billed for what the plan covers.
        log.warning(
            "ANTHROPIC_API_KEY of the environment is not used; set it in %s", config.SECRETS
        )
    if settings.bypass:
        log.warning("PERMISSIONS=bypass: Claude runs commands and edits files without asking")
    i18n.use(settings.language)
    asyncio.run(_run(settings))


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="saccadi",
        description="Work with the Claude Code sessions on this computer from Slack.",
    )
    parser.add_argument("--version", action="version", version=version("saccadi"))
    commands = {
        "run": "connect to Slack and serve (the default)",
        "setup": "ask for the settings and install the service",
        "check": "say what is missing",
    }
    described = "; ".join(f"{name}: {what}" for name, what in commands.items())
    parser.add_argument("command", nargs="?", choices=commands, default="run", help=described)
    command = parser.parse_args().command
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        if command == "run":
            _start()
        elif not asyncio.run(setup.setup() if command == "setup" else setup.check()):
            sys.exit(1)
    except config.ConfigError as error:
        sys.exit(f"saccadi: {error}")
    except KeyboardInterrupt, EOFError:
        sys.exit("\nsaccadi: stopped")
