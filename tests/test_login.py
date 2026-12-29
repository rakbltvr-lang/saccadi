"""The warning before the Claude login ends."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import LOGGED_IN, OWNER, World, until

from saccadi import bridge


def report(world: World, **fields: Any) -> None:
    (world.claude / "status.json").write_text(json.dumps({**LOGGED_IN, **fields}))


def ends_in(**time: float) -> str:
    return (datetime.now(UTC) + timedelta(**time)).isoformat().replace("+00:00", "Z")


def asked(world: World) -> int:
    file = world.claude / "asked"
    return len(file.read_text().split()) if file.exists() else 0


async def looks(world: World, times: int = 3) -> None:
    """Wait until the login was looked at some more times, and what follows a look was done."""
    goal = asked(world) + times
    await until(lambda: asked(world) >= goal)


def told(world: World, text: str) -> int:
    return sum(text in m["text"] for m in world.slack.of("chat.postMessage", world.main))


async def test_warns_once_before_the_login_ends_also_after_a_restart(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "LOGIN_LOOK_SECONDS", 0.0)
    report(world, loginExpiresAt=ends_in(days=8))
    await looks(world)
    assert not told(world, "claude auth login")
    report(world, loginExpiresAt=ends_in(days=6))
    await until(lambda: told(world, "claude auth login"))
    assert told(world, f"<@{OWNER}>") == 1
    # Noted after it was posted, so that a warning Slack refused is tried again.
    await until(lambda: world.store.setting("login_ends", ""))
    await world.stop()
    await world.start()
    await looks(world)
    assert told(world, "claude auth login") == 1
    monkeypatch.setattr(bridge, "LOGIN_WARN_SECONDS", 0.0)  # the next day
    await until(lambda: told(world, "claude auth login") > 1)


@pytest.mark.parametrize(
    "fields",
    [{"loggedIn": False, "loginExpiresAt": None}, {"loginExpiresAt": ends_in(days=-1)}],
)
async def test_warns_when_the_login_has_ended(
    world: World, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    monkeypatch.setattr(bridge, "LOGIN_LOOK_SECONDS", 0.0)
    report(world, loginExpiresAt=ends_in(days=1))
    await until(lambda: told(world, "claude auth login"))
    report(world, **fields)  # is told on the same day as the warning before it
    await until(lambda: told(world, "no longer valid"))
    await looks(world)
    assert told(world, "no longer valid") == 1


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "not json",
        "[]",
        "{}",
        '{"loggedIn": "no"}',
        '{"loggedIn": null, "loginExpiresAt": "2020-01-01T00:00:00Z"}',
        '{"loggedIn": true}',
        '{"loggedIn": true, "loginExpiresAt": 5}',
        '{"loggedIn": true, "loginExpiresAt": "soon"}',
        '{"loggedIn": true, "loginExpiresAt": "2020-01-01T00:00:00"}',
    ],
)
async def test_an_unclear_status_neither_alarms_nor_ends_the_timed_work(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    monkeypatch.setattr(bridge, "LOGIN_LOOK_SECONDS", 0.0)
    (world.claude / "status.json").write_text(answer)
    await looks(world)
    assert "timed work failed" not in caplog.text
    assert not told(world, "claude auth login")


async def test_looks_at_the_login_only_once_an_hour(world: World) -> None:
    await until(lambda: asked(world))
    await asyncio.sleep(0.3)  # many ticks
    assert asked(world) == 1


async def test_a_turn_without_a_login_points_to_the_command(world: World) -> None:
    channel = await world.open(task="logged out")
    await until(lambda: world.slack.said(f"<@{OWNER}> 🔑", channel))
    assert world.slack.said("`claude auth login`", channel)
    assert not world.slack.said("/login ", channel)
    assert not world.slack.said("Please run", channel)


async def test_after_a_sign_in_on_the_computer_the_next_message_uses_it(world: World) -> None:
    channel = await world.open(task="logged out")
    await until(lambda: world.slack.said(f"<@{OWNER}> 🔑", channel))
    connected = len(world.connected)
    await world.slack.say(channel, "go on")
    await until(lambda: world.slack.said("answer: go on", channel))
    assert len(world.connected) == connected + 1  # the old process may hold the old login


async def test_slack_only_tells_where_to_sign_in(world: World) -> None:
    await world.slack.say(world.main, "!login")
    await until(lambda: told(world, "claude auth login"))
    assert not world.prompts
