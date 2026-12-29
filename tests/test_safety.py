"""What a new user gets: Claude asks, and Slack cannot loosen what the settings file holds."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionUpdate
from claude_agent_sdk.types import PermissionRuleValue
from conftest import OWNER, World, until
from slack_sdk.web.async_client import AsyncWebClient

from saccadi import config, setup


@pytest.fixture
async def fresh(world: World) -> World:
    """The bridge with only the settings that have no default."""
    await world.stop()
    world.settings = config.Config("xoxb-test", "xapp-test", OWNER, world.root)
    await world.start()
    return world


async def test_sessions_ask_and_cannot_change_to_bypass(fresh: World) -> None:
    channel = await fresh.open()
    await until(lambda: fresh.slack.said("✅ Done", channel))
    options = fresh.options[-1]
    assert options.permission_mode == "default"
    assert "allow-dangerously-skip-permissions" not in options.extra_args
    sandbox = json.loads(str(options.settings))["sandbox"]
    assert sandbox["enabled"] and sandbox["failIfUnavailable"]
    assert not sandbox["autoAllowBashIfSandboxed"]


@pytest.mark.parametrize("name", ["bypassPermissions", "dontAsk"])
async def test_modes_that_need_the_settings_file(fresh: World, name: str) -> None:
    await fresh.slack.command(fresh.main, f"mode {name}")
    refused = name == "bypassPermissions"
    await until(lambda: fresh.slack.said("PERMISSIONS=bypass" if refused else f"*{name}* applies"))
    assert fresh.store.open_sessions()[0].mode == (None if refused else name)


async def test_a_stored_bypass_mode_ends_with_the_setting(world: World) -> None:
    await world.slack.command(world.main, "mode bypassPermissions")
    await until(lambda: world.store.open_sessions()[0].mode == "bypassPermissions")
    await world.stop()
    world.settings = replace(world.settings, bypass=False)
    await world.start()
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("answer: hello", world.main))
    assert world.options[-1].permission_mode == "default"
    assert world.store.open_sessions()[0].mode is None  # nor do the lists show it any more


async def test_an_approved_plan_goes_back_to_asking(fresh: World) -> None:
    fresh.tools["plan"] = ("ExitPlanMode", {"plan": "1. a"}, [])
    await fresh.slack.command(fresh.main, "mode plan")
    await until(lambda: fresh.store.open_sessions()[0].mode == "plan")
    await fresh.slack.say(fresh.main, "plan")
    _, request = await until(lambda: fresh.slack.card("approve_once", fresh.main))
    await fresh.slack.click(fresh.main, "approve_once", request)
    [decision] = await until(lambda: fresh.decisions)
    assert [u.mode for u in decision.updated_permissions] == ["default"]


async def test_the_shell_command_is_off(fresh: World) -> None:
    await fresh.slack.say(fresh.main, "!sh touch ran")
    await until(lambda: fresh.slack.said("SHELL_COMMAND=on", fresh.main))
    assert not (fresh.root / "ran").exists() and not fresh.prompts


@pytest.mark.parametrize(
    ("tool", "data", "card"),
    [
        ("mcp__bridge__list_sessions", {}, False),
        ("mcp__bridge__send_file", {"path": "a.txt"}, False),
        ("mcp__bridge__send_file", {"path": "../outside.txt"}, True),
        ("mcp__bridge__send_file", {"path": "link.txt"}, True),
        ("mcp__bridge__send_file", {"path": "~/.ssh/id_ed25519"}, True),
        ("mcp__bridge__send_file", {}, False),  # the folder itself, which the tool refuses
        ("mcp__bridge__slack_api", {"method": "chat.delete"}, True),
        ("mcp__bridge__open_session", {"project": "alpha", "prompt": "x"}, True),
        ("mcp__bridge__tell_session", {"channel": "C1", "message": "x"}, True),
        ("mcp__bridge__schedule_prompt", {"prompt": "look at /tmp"}, False),
        ("mcp__bridge__schedule_prompt", {"prompt": " /config a=b"}, True),
        ("mcp__other__list_sessions", {}, True),
        ("list_sessions", {}, True),
    ],
)
async def test_which_of_the_bridges_tools_need_a_card(
    fresh: World, tool: str, data: dict[str, str], card: bool
) -> None:
    (fresh.root.parent / "outside.txt").write_text("x")
    (fresh.root / "link.txt").symlink_to(fresh.root.parent / "outside.txt")
    rule = PermissionUpdate(
        "addRules", [PermissionRuleValue(tool)], "allow", destination="localSettings"
    )
    fresh.tools["tool"] = (tool, data, [rule])
    await fresh.slack.say(fresh.main, "tool")
    if card:
        _, request = await until(lambda: fresh.slack.card("approve_once", fresh.main))
        # What goes out of the session's reach is asked each time.
        always = fresh.slack.card("approve_always", fresh.main) is not None
        assert always == (not tool.startswith("mcp__bridge__"))
        await fresh.slack.click(fresh.main, "approve_once", request)
    await until(lambda: fresh.decisions)
    assert isinstance(fresh.decisions[0], PermissionResultAllow)
    assert (fresh.slack.card("approve_once", fresh.main) is not None) == card


async def test_an_api_key_reaches_only_claude(world: World) -> None:
    await world.stop()
    world.settings = replace(world.settings, api_key="sk-ant-" + "a" * 30)
    await world.start()
    channel = await world.open(task="logged out")
    await until(lambda: world.slack.said("Check ANTHROPIC_API_KEY", channel))
    assert world.options[-1].env == {"ANTHROPIC_API_KEY": world.settings.api_key}
    assert world.settings.api_key not in repr(world.settings) + str(world.slack.calls)
    assert not world.slack.said("claude auth login")


def test_a_missing_program_is_named(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    for name in config.NEEDED:
        with pytest.raises(config.ConfigError, match=f"program {name} was not found"):
            config.check_programs()
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    config.check_programs()


async def test_a_command_outside_the_sandbox_is_asked_each_time(fresh: World) -> None:
    rule = PermissionUpdate(
        "addRules", [PermissionRuleValue("Bash", "git:*")], "allow", destination="localSettings"
    )
    data = {"command": "git status", "dangerouslyDisableSandbox": True}
    fresh.tools["tool"] = ("Bash", data, [rule])
    await fresh.slack.say(fresh.main, "tool")
    await until(lambda: fresh.slack.card("approve_once", fresh.main))
    assert fresh.slack.card("approve_always", fresh.main) is None
    hook = fresh.options[-1].hooks["PreToolUse"][0].hooks[0]
    asked = await hook({"tool_input": data, "permission_mode": "default"}, None, {})
    assert asked["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert not await hook({"tool_input": data, "permission_mode": "bypassPermissions"}, None, {})
    assert not await hook({"tool_input": {"command": "ls"}}, None, {})


@pytest.mark.parametrize(
    ("method", "key"),
    [
        ("auth.test", "SLACK_BOT_TOKEN"),
        ("apps.connections.open", "SLACK_APP_TOKEN"),
        ("users.info", "SLACK_OWNER_USER_ID"),
    ],
)
async def test_what_slack_refuses_is_named_before_anything_is_created(
    fresh: World, method: str, key: str
) -> None:
    client = AsyncWebClient(token="xoxb-test", base_url=f"{fresh.slack.url}/api/")
    await setup.check_slack(client, fresh.settings)
    fresh.slack.fail[method] = "refused_for_a_test"
    with pytest.raises(config.ConfigError, match=f"{key} .*refused_for_a_test") as raised:
        await setup.check_slack(client, fresh.settings)
    assert "xoxb-test" not in str(raised.value) and "xapp-test" not in str(raised.value)
