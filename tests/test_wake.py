"""Commands that need the session's process start it, without a turn."""

import asyncio
from typing import Any

import pytest
from conftest import FakeClaude, World, until
from test_parity import first_turn, server

from saccadi import session


def shown(world: World) -> bool:
    return bool(world.slack.said("*web* · 🟢 connected"))


async def fall_asleep(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "IDLE_SECONDS", 0.05)
    world.mcp = [server("web")]
    await first_turn(world)
    await until(lambda: world.disconnected == 1)


async def test_a_sleeping_session_wakes_for_mcp_and_falls_asleep_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await fall_asleep(world, monkeypatch)
    await world.slack.command(world.main, "mcp")
    await until(lambda: shown(world))
    assert world.connected[1:] == [(str(world.root), "sid-1")]
    await until(lambda: world.disconnected == 2)
    assert world.prompts == ["first"]
    await world.slack.say(world.main, "later")
    await until(lambda: world.slack.said("answer: later", world.main))


async def test_a_button_wakes_the_session(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await fall_asleep(world, monkeypatch)
    await world.slack.click(world.main, "mcp_off", "web")
    await until(lambda: world.slack.said("*web* · ⚪ off", world.main))
    assert world.mcp_calls == [("web", False)] and world.prompts == ["first"]


async def test_a_new_process_gets_time_to_list_and_connect_its_servers(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    looks = [[], [server("web", "pending")], [server("web")], [server("web"), server("docs")]]

    async def status(self: FakeClaude) -> dict[str, Any]:
        return {"mcpServers": looks.pop(0) if len(looks) > 1 else looks[0]}

    monkeypatch.setattr(FakeClaude, "get_mcp_status", status)
    await world.slack.command(world.main, "mcp")
    await until(lambda: shown(world))
    assert world.slack.said("*docs* · 🟢 connected")


async def test_commands_at_the_same_time_start_one_process(world: World) -> None:
    world.mcp = [server("web")]
    world.may_connect.clear()
    await world.slack.command(world.main, "mcp")
    await world.slack.command(world.main, "skills")
    await until(lambda: world.connected)
    await asyncio.sleep(0.05)
    world.may_connect.set()
    await until(lambda: shown(world) and world.slack.said("!e2e"))
    assert len(world.connected) == 1 and world.prompts == []


@pytest.mark.parametrize("first", ["command", "message"])
async def test_a_message_and_a_wake_share_the_process(world: World, first: str) -> None:
    world.mcp = [server("web")]
    world.may_connect.clear()
    if first == "message":
        await world.slack.say(world.main, "hi")
        await until(lambda: world.connected)
    await world.slack.command(world.main, "mcp")
    await until(lambda: world.connected)
    if first == "command":
        await world.slack.say(world.main, "hi")
    await asyncio.sleep(0.05)
    world.may_connect.set()
    await until(lambda: shown(world))
    await until(lambda: world.slack.said("answer: hi", world.main))
    assert len(world.connected) == 1 and world.prompts == ["hi"]


async def test_a_stop_during_a_wake_takes_back_only_the_message(world: World) -> None:
    world.mcp = [server("web")]
    world.may_connect.clear()
    await world.slack.command(world.main, "mcp")
    await until(lambda: world.connected)
    await world.slack.say(world.main, "delete it all")
    await asyncio.sleep(0.05)
    await world.slack.command(world.main, "stop")
    await until(lambda: world.slack.said("⏹️ Stopping."))
    world.may_connect.set()
    await until(lambda: shown(world))
    await world.slack.say(world.main, "new")
    await until(lambda: world.slack.said("answer: new", world.main))
    assert world.prompts == ["new"]


async def test_closing_a_session_ends_its_wake(world: World) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.stop()
    world.may_connect.clear()
    await world.start()
    await world.slack.command(channel, "mcp")
    await until(lambda: len(world.connected) == 2)
    await world.slack.click(None, "close_session", channel)
    await until(lambda: world.slack.said("The session was closed"))
    await until(lambda: world.slack.of("conversations.archive"))


async def test_settings_changed_during_a_wake_hold_for_the_next_message(world: World) -> None:
    world.mcp = [server("web")]
    world.may_connect.clear()
    await world.slack.command(world.main, "mcp")
    await until(lambda: world.connected)
    await world.slack.command(world.main, "effort high")
    await until(lambda: world.slack.said("*high* applies"))
    world.may_connect.set()
    await until(lambda: shown(world))
    await world.slack.say(world.main, "hi")
    await until(lambda: world.slack.said("answer: hi", world.main))
    assert len(world.connected) == 2 and world.options[-1].effort == "high"


async def test_a_wake_prepares_the_process_like_a_message(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await fall_asleep(world, monkeypatch)
    world.lost.add("sid-1")
    await world.slack.command(world.main, "model fable")
    await until(lambda: world.slack.said("is *fable*"))
    await world.slack.command(world.main, "mcp")
    await until(lambda: shown(world))
    assert world.slack.said("old conversation of this session was not found", world.main)
    assert (world.options[-1].resume, world.options[-1].model) == (None, "fable")


async def test_a_failed_wake_is_reported_once_and_the_session_goes_on(world: World) -> None:
    tries: list[Any] = []
    factory = world.factory

    def broken(options: Any) -> Any:
        tries.append(options)
        raise RuntimeError("claude not found")

    world.factory = broken
    await world.stop()
    await world.start()
    await world.slack.command(world.main, "mcp")
    await until(lambda: world.slack.said("claude not found"))
    await asyncio.sleep(0.05)
    assert len(tries) == 1
    world.factory = factory
    await world.stop()
    await world.start()
    world.mcp = [server("web")]
    await world.slack.command(world.main, "mcp")
    await until(lambda: shown(world))


async def test_a_session_waiting_for_a_slot_says_so(world: World) -> None:
    world.stuck = True
    for _ in range(2):
        await world.open()
    await until(lambda: len(world.prompts) == 2)
    channel = await world.open()
    await until(lambda: world.slack.said("I start when there is room", channel))
    await world.slack.command(channel, "mcp")
    await until(lambda: world.slack.said("The session waits in line"))


async def test_a_request_moves_to_the_process_that_replaces_its_own(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.mcp = [server("web")]
    await first_turn(world)
    asked: list[FakeClaude] = []

    async def status(self: FakeClaude) -> dict[str, Any]:
        asked.append(self)
        if len(asked) == 1:  # the SDK leaves a request open when its process is dropped
            await asyncio.Event().wait()
        return {"mcpServers": world.mcp}

    monkeypatch.setattr(FakeClaude, "get_mcp_status", status)
    await world.slack.command(world.main, "mcp")
    await until(lambda: asked)
    await world.slack.command(world.main, "effort low")
    await until(lambda: world.slack.said("*low* applies"))
    await world.slack.say(world.main, "later")
    await until(lambda: shown(world))
    assert len(world.connected) == 2 and asked[0] is not asked[1]


async def test_the_process_is_not_dropped_while_a_request_uses_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await fall_asleep(world, monkeypatch)

    async def slow(self: FakeClaude) -> dict[str, Any]:
        await asyncio.sleep(0.3)
        return {"mcpServers": world.mcp}

    monkeypatch.setattr(FakeClaude, "get_mcp_status", slow)
    await world.slack.command(world.main, "mcp")
    await until(lambda: shown(world))
    assert len(world.connected) == 2
    await until(lambda: world.disconnected == 2)


async def test_a_command_is_answered_when_a_message_takes_the_worker_to_the_line(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.idle(channel)
    world.stuck = True
    for _ in range(2):  # both slots are taken
        await world.open()
    await until(lambda: len(world.prompts) == 3)
    ending, may_end = asyncio.Event(), asyncio.Event()

    async def disconnect(self: FakeClaude) -> None:
        ending.set()
        await may_end.wait()

    monkeypatch.setattr(FakeClaude, "disconnect", disconnect)
    world.unasked.put_nowait(None)
    await ending.wait()
    await world.slack.say(channel, "later")
    await world.slack.command(channel, "mcp")
    await asyncio.sleep(0.1)
    may_end.set()
    await until(lambda: world.slack.said("The session waits in line"))
