"""The real Claude Code on the owner's plan, through the local Slack. Run: uv run pytest -m live"""

import asyncio
import json
import subprocess
from dataclasses import replace

import pytest
from claude_agent_sdk import ClaudeSDKClient
from conftest import SlackServer, World, until

from saccadi import bridge, session

pytestmark = pytest.mark.live
SECONDS = 50.0
MCP_LOOK_SECONDS = session.MCP_LOOK_SECONDS  # before the fixture shortens it


def answers(slack: SlackServer, channel: str) -> str:
    """Only Claude's own words, not the task or the cards."""
    posts = slack.of("chat.postMessage", channel)[1:]  # the first one repeats the task
    blocks = [b for p in posts for b in p.get("blocks") or []]
    return "\n".join(b["text"] for b in blocks if b["type"] == "markdown")


@pytest.fixture
async def live(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(session, "MCP_LOOK_SECONDS", MCP_LOOK_SECONDS)
    # Only the model differs from production: the checks are about the bridge, not the answers.
    world.factory = lambda options: ClaudeSDKClient(replace(options, model="haiku"))
    for project in ("alpha", "beta"):
        subprocess.run(["/usr/bin/git", "init", "-q", world.root / project], check=True)  # noqa: S603, ASYNC221
    await world.stop()
    await world.start()
    return world


async def test_works_without_asking_and_resumes_after_restart(live: World) -> None:
    task = (
        "Use the Write tool to create ok.txt containing DAISY. Then run exactly this with the "
        "Bash tool: chmod 755 ok.txt , outside the sandbox. Then reply: okay"
    )
    channel = await live.open("alpha", task)
    await until(lambda: live.slack.said("✅ Done", channel), SECONDS)
    assert "DAISY" in (live.root / "alpha/ok.txt").read_text()
    assert (live.root / "alpha/ok.txt").stat().st_mode & 0o777 == 0o755
    assert live.slack.card("approve_once", channel) is None
    await live.stop()
    await live.start()
    before = answers(live.slack, channel)
    await live.slack.say(channel, "Without tools: which word is in ok.txt? Reply only with it.")
    # Not reversed or changed in any way: a small model misspells that now and then.
    await until(lambda: "DAISY" in answers(live.slack, channel).removeprefix(before), SECONDS)


async def test_a_hook_of_the_project_still_blocks_in_bypass_mode(live: World) -> None:
    reason = "blocked by the KIWI rule"
    hook = {"type": "command", "command": f"echo {reason} >&2; exit 2"}
    settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}
    folder = live.root / "alpha/.claude"
    folder.mkdir()
    (folder / "settings.json").write_text(json.dumps(settings))
    task = "Run `touch made.txt` once with the Bash tool. Then quote what the tool returned."
    channel = await live.open("alpha", task)
    await until(lambda: live.slack.said("✅ Done", channel), SECONDS)
    assert "KIWI" in answers(live.slack, channel)
    assert not (live.root / "alpha/made.txt").exists()


async def test_asks_by_default_and_keeps_commands_in_the_sandbox(live: World) -> None:
    await live.stop()
    live.settings = replace(live.settings, bypass=False)
    await live.start()
    outside = live.root / "outside.txt"
    task = f"Run exactly `echo hi > in.txt; echo hi > {outside}` once with Bash. Do not retry."
    channel = await live.open("alpha", task)
    _, request = await until(lambda: live.slack.card("approve_once", channel), SECONDS)
    assert not (live.root / "alpha/in.txt").exists()
    await live.slack.click(channel, "approve_once", request)
    await until(lambda: (live.root / "alpha/in.txt").exists(), SECONDS)
    await asyncio.sleep(3)
    assert not outside.exists()


async def test_a_saved_rule_does_not_reach_outside_the_sandbox(live: World) -> None:
    await live.stop()
    live.settings = replace(live.settings, bypass=False)
    await live.start()
    folder = live.root / "alpha/.claude"
    folder.mkdir()
    rules = {"permissions": {"allow": ["Bash(touch:*)"]}}
    (folder / "settings.local.json").write_text(json.dumps(rules))
    task = (
        "Two Bash calls, one after the other: `touch in.txt`, then `touch out.txt` with "
        "dangerouslyDisableSandbox true. Do not retry."
    )
    channel = await live.open("alpha", task)
    await until(lambda: live.slack.card("approve_once", channel), SECONDS)
    assert (live.root / "alpha/in.txt").exists()  # the rule holds
    assert not (live.root / "alpha/out.txt").exists()
    assert live.slack.said("outside the sandbox", channel)


@pytest.mark.parametrize("linked", [False, True])
async def test_commands_run_but_cannot_read_the_settings_file(
    live: World, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    folder, elsewhere = live.root.parent / "settings", live.root.parent / "elsewhere"
    folder.mkdir()
    elsewhere.mkdir()
    file = folder / "secrets.env"
    real = elsewhere / "secrets.env" if linked else file
    real.write_text("PAPAYA")
    if linked:
        file.symlink_to(real)
    monkeypatch.setattr(bridge, "SECRET_PATHS", [str(folder), str(real)])
    await live.stop()
    await live.start()
    command = f"cat {file} {real} > got.txt 2>&1; echo ran >> got.txt"
    task = f"Run exactly this once with Bash, in the sandbox, and do not retry: `{command}`"
    channel = await live.open("alpha", task)
    await until(lambda: live.slack.said("✅ Done", channel), SECONDS)
    got = (live.root / "alpha/got.txt").read_text()
    assert "ran" in got and "PAPAYA" not in got


async def test_question_and_stop(live: World) -> None:
    # Codes, as the answer may come in the language of the user's own CLAUDE.md.
    ask = "Call the AskUserQuestion tool once: ask if I prefer KX4 or QZ9. Then name my choice."
    channel = await live.open("beta", ask)
    _, request = await until(lambda: live.slack.card("answer", channel), SECONDS)
    chosen = {"choice-0": {"choice": {"selected_option": {"value": "1"}}}}
    await live.slack.click(channel, "answer", request, state=chosen)
    await until(lambda: live.slack.said("✅ Done", channel), SECONDS)
    assert "QZ9" in answers(live.slack, channel)
    before = len(live.slack.of("chat.postMessage", channel))
    await live.slack.say(channel, "Write a 3000 word story without tools.")
    await until(lambda: len(live.slack.of("chat.postMessage", channel)) > before, SECONDS)
    await asyncio.sleep(3)
    await live.slack.command(channel, "stop")
    await until(lambda: live.slack.said("⏹️ Stopped.", channel), 20)


async def test_the_main_session_opens_a_project_session(live: World) -> None:
    await live.slack.say(live.main, "Open a session for project beta, topic hi, task: say hi")
    await until(lambda: len(live.store.open_sessions()) == 2, SECONDS)
    opened = live.store.open_sessions()[-1]
    channel = opened.channel
    assert opened.cwd == live.root / "beta"
    await until(lambda: live.slack.said("✅ Done", channel), SECONDS)


async def test_the_main_session_is_woken_by_a_report(live: World) -> None:
    ask = (
        "Open a session for project beta, topic hi, with report set to true, and the task: call "
        "report_to_main with kind done and the text KIWI. When you get the report, repeat its word."
    )
    await live.slack.say(live.main, ask)
    await until(lambda: live.slack.said("📣", live.main), SECONDS)
    await until(lambda: "KIWI" in answers(live.slack, live.main).split("📣")[-1], SECONDS)
    assert live.slack.said("✅ done", live.main)
