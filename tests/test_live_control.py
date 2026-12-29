"""Terminal parity with the real Claude Code. Run: uv run pytest -m live"""

import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from claude_agent_sdk import (
    ClaudeSDKClient,
    fork_session,
    get_session_info,
    get_session_messages,
    list_sessions,
)
from conftest import World, until
from test_live import SECONDS, answers, live  # noqa: F401  (a fixture)

from saccadi import bridge, machine, session, terminal

pytestmark = pytest.mark.live


@pytest.fixture
def real(live: World, monkeypatch: pytest.MonkeyPatch) -> World:  # noqa: F811
    """Also the real conversations of this computer instead of the fakes."""
    monkeypatch.setattr(session, "get_session_info", get_session_info)
    monkeypatch.setattr(bridge, "get_session_info", get_session_info)
    monkeypatch.setattr(bridge, "fork_session", fork_session)
    monkeypatch.setattr(terminal, "list_sessions", list_sessions)
    monkeypatch.setattr(terminal, "get_session_messages", get_session_messages)
    monkeypatch.setattr(terminal, "run", machine.run)
    monkeypatch.setattr(bridge, "LOOK_SECONDS", 3600.0)
    return live


def finished(world: World, channel: str) -> int:
    return sum("✅ Done" in d["text"] for d in world.slack.of("chat.update", channel))


async def test_a_second_message_steers_the_running_turn(real: World) -> None:
    task = "Run `sleep 12` with the Bash tool in the foreground, then reply only: APPLE"
    channel = await real.open("alpha", task)
    await until(lambda: real.slack.said("Working", channel), SECONDS)
    await real.slack.say(channel, "Also end your reply with the word PEAR.")
    await until(lambda: real.slack.said("✅ Done", channel), SECONDS)
    assert "PEAR" in answers(real.slack, channel)
    assert real.slack.said("Handed to the running work", channel)


async def test_stop_also_forgets_a_steered_message(real: World) -> None:
    channel = await real.open("alpha", "Run `sleep 20` with the Bash tool in the foreground.")
    await until(lambda: real.slack.said("Working", channel), SECONDS)
    await real.slack.say(channel, "Also create late.txt with Bash.")
    await until(lambda: real.slack.said("Handed to the running work", channel))
    await real.slack.command(channel, "stop")
    await until(lambda: real.slack.said("⏹️ Stopped.", channel), 20)
    await asyncio.sleep(15)
    assert not (real.root / "alpha/late.txt").exists()
    await real.slack.say(channel, "Without tools: 40+2? Reply only with the number.")
    await until(lambda: "42" in answers(real.slack, channel), SECONDS)


async def test_a_result_arrives_as_a_file_without_asking_for_one(real: World) -> None:
    channel = await real.open("alpha", "Write a two line poem to poem.txt and let me see the file.")
    await until(lambda: real.slack.said("✅ Done", channel), SECONDS)
    assert real.slack.of("upload"), answers(real.slack, channel)
    assert real.slack.of("files.completeUploadExternal")[0]["channel_id"] == channel


async def test_builtin_commands_and_a_model_change_keep_the_conversation(real: World) -> None:
    channel = await real.open("alpha", "Remember the word DAISY. Reply only: okay")
    await until(lambda: real.slack.said("✅ Done", channel), SECONDS)
    await real.slack.say(channel, "!context")
    await until(lambda: real.slack.said("Context Usage", channel), SECONDS)
    await real.slack.command(channel, "effort low")
    await until(lambda: real.slack.said("*low* applies"))
    await real.slack.say(channel, "Which word? Reply only with it.")
    await until(lambda: "DAISY" in answers(real.slack, channel), SECONDS)
    before = real.store.open_sessions()[-1].session_id
    for command in ("!compact", "!clear"):
        done = finished(real, channel)
        await real.slack.say(channel, command)
        async with asyncio.timeout(SECONDS):
            while finished(real, channel) == done:  # noqa: ASYNC110
                await asyncio.sleep(0.1)
    assert real.store.open_sessions()[-1].session_id != before  # a new, empty conversation


async def test_plan_mode_asks_once_then_works(real: World) -> None:
    channel = await real.open("alpha", "Reply only: ready")
    await until(lambda: real.slack.said("✅ Done", channel), SECONDS)
    await real.slack.command(channel, "mode plan")
    await until(lambda: real.slack.said("*plan* applies"))
    await real.slack.say(
        channel, "Plan: create plan.txt containing OK with Bash. Do not explore; present the plan."
    )
    _, request = await until(lambda: real.slack.card("approve_once", channel), 90)
    assert not (real.root / "alpha/plan.txt").exists()
    await real.slack.click(channel, "approve_once", request)
    await until(lambda: (real.root / "alpha/plan.txt").exists(), SECONDS)


async def test_an_exhausted_plan_plans_the_rest(real: World, tmp_path: Path) -> None:
    """The real Claude Code against a server that answers like Anthropic at the limit."""
    resets = int(time.time()) + 3600

    async def refuse(request: web.Request) -> web.Response:
        error = {"type": "rate_limit_error", "message": "limit"}
        prefix = "anthropic-ratelimit-unified"
        headers = {f"{prefix}-status": "rejected", f"{prefix}-reset": str(resets)}
        headers[f"{prefix}-representative-claim"] = "five_hour"
        return web.json_response({"type": "error", "error": error}, status=429, headers=headers)

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", refuse)
    runner = web.AppRunner(application)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    env = {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{runner.addresses[0][1]}",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),  # keeps the real login out of it
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-fake",
        "NO_PROXY": "127.0.0.1",
    }
    real.factory = lambda options: ClaudeSDKClient(replace(options, env=env))
    await real.stop()
    await real.start()
    await real.slack.say(real.main, "hello")
    await until(lambda: real.slack.said("I go on by myself", real.main), SECONDS)
    [job] = real.store.jobs()
    assert (job.due_at, job.prompt) == (resets + 60, session.CONTINUE)
    await runner.cleanup()


async def test_a_terminal_conversation_continues_in_slack(real: World) -> None:
    code, output = await asyncio.wait_for(
        machine.run(
            *("claude", "-p", "Remember CHERRY. Reply only: okay", "--model", "haiku"),
            *("--output-format", "json"),
            cwd=real.root / "beta",
        ),
        SECONDS,
    )
    assert code == 0, output
    sid = json.loads(output)["session_id"]
    await real.slack.command(real.main, f"resume {sid}")
    await until(lambda: len(real.store.open_sessions()) == 2)
    channel = real.store.open_sessions()[-1].channel
    await real.slack.say(channel, "Which word should you remember? Reply only with it.")
    await until(lambda: "CHERRY" in answers(real.slack, channel), SECONDS)


async def test_claude_plans_its_own_later_work(real: World) -> None:
    at = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
    channel = await real.open("alpha", f"On {at} at 09:00 remind me to call Ann. Then reply: ok")
    await until(lambda: real.slack.said("✅ Done", channel), SECONDS)
    [job] = real.store.jobs()
    assert datetime.fromtimestamp(job.due_at).strftime("%F %H:%M") == f"{at} 09:00"
    assert job.channel == channel


async def test_a_sleeping_session_wakes_without_a_turn(
    real: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str | None] = []
    ended: list[str | None] = []

    class Counted(ClaudeSDKClient):
        async def connect(self, prompt: Any = None) -> None:
            started.append(self.options.resume)
            await super().connect(prompt)

        async def disconnect(self) -> None:
            await super().disconnect()
            ended.append(self.options.resume)

    real.factory = lambda options: Counted(replace(options, model="haiku"))
    await real.stop()
    await real.start()
    monkeypatch.setattr(session, "IDLE_SECONDS", 3.0)
    channel = await real.open("alpha", "Remember the word DAISY. Reply only: okay")
    await until(lambda: ended, SECONDS)
    sid = real.store.open_sessions()[-1].session_id
    assert sid
    before = len(get_session_messages(sid)), len(real.slack.of("chat.postMessage", channel))
    await real.slack.command(channel, "mcp")
    await until(lambda: real.slack.said("*bridge* · 🟢 connected"), SECONDS)
    await until(lambda: len(ended) == 2, SECONDS)
    assert started == [None, sid]
    # No turn: neither the conversation nor the channel has anything new.
    after = len(get_session_messages(sid)), len(real.slack.of("chat.postMessage", channel))
    assert after == before
    await real.slack.command(channel, "skills")
    await until(lambda: "!compact" in str(real.slack.calls), SECONDS)
    await real.slack.say(channel, "Which word? Reply only with it.")
    await until(lambda: "DAISY" in answers(real.slack, channel), SECONDS)
