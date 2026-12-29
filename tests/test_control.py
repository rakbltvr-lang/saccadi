"""Terminal parity: steering, settings, files, continuing sessions, plans, the panel."""

import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import PermissionResultAllow
from conftest import OWNER, RESETS, World, until
from mcp import Client
from slack_sdk.web.async_client import AsyncWebClient

from saccadi import bridge, config, session, terminal, tools
from saccadi.chat import Chat, FileError
from saccadi.store import Row, Store


def attached(world: World, name: str = "../a b.png") -> dict[str, Any]:
    url = f"{world.slack.url}/files/x"
    return {"id": "F1", "name": name, "mimetype": "image/png", "url_private_download": url}


def past(world: World, sid: str = "old") -> None:
    world.past[sid] = SimpleNamespace(
        session_id=sid, cwd=str(world.root / "beta"), summary="Old work", last_modified=1.0
    )


async def call(world: World, channel_kind: str, name: str, args: dict[str, Any]) -> Any:
    """Run one of the bridge's tools through the MCP server Claude gets."""
    main = [o for o in world.options if o.cwd == world.root]
    project = [o for o in world.options if o.cwd != world.root]
    servers: Any = (main if channel_kind == "main" else project)[-1].mcp_servers
    async with Client(servers["bridge"]["instance"]) as client:
        return await client.call_tool(name, args)


async def test_a_message_reaches_the_running_turn(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.say(channel, "do this too")
    await until(lambda: world.slack.said("answer: do this too", channel))
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.slack.say(channel, "later")
    await until(lambda: world.slack.said("answer: later", channel))


async def test_a_stop_also_ends_the_process_that_holds_a_steered_message(world: World) -> None:
    world.slow_steer = True
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.say(channel, "do this too")
    await until(lambda: "do this too" in world.prompts)
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    await until(lambda: world.disconnected == 1)
    assert len(set(world.withdrawn)) == 1  # the steered message, not the turn's own prompt
    await world.slack.say(channel, "later")
    await until(lambda: world.slack.said("answer: later", channel))


async def test_a_message_blocked_by_a_hook_does_not_hang_the_turn(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.say(channel, "blocked")
    await world.slack.say(channel, "go on")
    await until(lambda: world.slack.said("was not processed", channel))
    await world.slack.say(channel, "later")
    await until(lambda: world.slack.said("answer: later", channel))


async def test_new_settings_hold_for_the_very_next_message(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.command(channel, "mode ask")
    await until(lambda: world.slack.said("I ask you for every permission"))
    await world.slack.say(channel, "careful")
    await until(lambda: world.slack.said("In line", channel))
    assert "careful" not in world.prompts
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    await world.slack.say(channel, "new")
    await until(lambda: "new" in world.prompts)
    assert world.options[-1].permission_mode == "default"


async def test_messages_queued_at_a_restart_are_kept(world: World) -> None:
    world.may_connect.clear()
    channel = await world.open(task="first")
    await until(lambda: world.connected)
    await world.slack.say(channel, "following")
    await until(lambda: world.slack.said("In line", channel))
    await world.stop()
    world.may_connect.set()
    await world.start()
    await until(lambda: world.slack.said("answer: following", channel))
    assert world.prompts == ["first", "following"]


async def test_settings_apply_to_the_same_conversation_and_survive(world: World) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    for command in ("model fable", "effort high", "mode plan"):
        await world.slack.command(channel, command)
    await until(lambda: world.slack.said("*plan* applies"))
    await world.slack.say(channel, "go on")
    await until(lambda: "go on" in world.prompts)
    options = world.options[-1]
    chosen = (options.model, options.effort, options.permission_mode, options.resume)
    assert chosen == ("fable", "high", "plan", "sid-1")
    row = next(r for r in world.store.open_sessions() if r.channel == channel)
    assert (row.model, row.effort, row.mode) == ("fable", "high", "plan")


@pytest.mark.parametrize("command", ["model --evil", "effort en", "mode nope"])
async def test_bad_settings_change_nothing(world: World, command: str) -> None:
    await world.slack.command(world.main, command)
    await until(lambda: world.slack.of("respond"))
    [row] = world.store.open_sessions()
    assert (row.model, row.effort, row.mode) == (None, None, None)


async def test_an_approved_plan_ends_plan_mode(world: World) -> None:
    world.tools["plan"] = ("ExitPlanMode", {"plan": "step"}, [])
    await world.slack.command(world.main, "mode plan")
    await until(lambda: world.slack.said("*plan* applies"))
    await world.slack.say(world.main, "plan")
    _, request = await until(lambda: world.slack.card("approve_once", world.main))
    await world.slack.click(world.main, "approve_once", request)
    await until(lambda: world.decisions)
    decision = world.decisions[0]
    assert isinstance(decision, PermissionResultAllow) and decision.updated_permissions
    assert decision.updated_permissions[0].mode == "bypassPermissions"
    await until(lambda: world.store.open_sessions()[0].mode is None)


async def test_an_approved_plan_does_not_end_ask_mode(world: World) -> None:
    world.tools["plan"] = ("ExitPlanMode", {"plan": "step"}, [])
    await world.slack.command(world.main, "mode ask")
    await until(lambda: world.slack.said("I ask you for every permission"))
    await world.slack.say(world.main, "plan")
    _, request = await until(lambda: world.slack.card("approve_once", world.main))
    await world.slack.click(world.main, "approve_once", request)
    await until(lambda: world.slack.said("✅ Done", world.main))
    assert not world.decisions[0].updated_permissions
    assert world.store.open_sessions()[0].mode == "default"


async def test_exclamation_runs_bridge_and_claude_commands(world: World) -> None:
    await world.slack.say(world.main, "!pc")
    await until(lambda: world.slack.said("Disk: 500 GB", world.main))
    await world.slack.say(world.main, "!context")
    await until(lambda: world.slack.said("answer: /context", world.main))
    await world.slack.say(world.main, "! careful")
    await until(lambda: "! careful" in world.prompts)
    assert world.prompts == ["/context", "! careful"]


async def test_attached_files_are_saved_and_named_in_the_prompt(world: World) -> None:
    files = [attached(world)]
    await world.slack.say(world.main, "look", subtype="file_share", files=files)
    [prompt] = await until(lambda: world.prompts)
    path = Path(prompt.split("- ")[1].split(" (")[0])
    assert path.read_bytes() == b"content"
    assert path.parent.parent.name == "files" and path.name == "F1-_a_b.png"


async def test_a_voice_message_is_a_prompt_and_keeps_its_place(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard = asyncio.Event()

    async def transcribe(path: Path) -> str:
        await heard.wait()
        return "run the tests"

    monkeypatch.setattr("saccadi.bridge.voice.transcribe", transcribe)
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    await world.slack.say(world.main, "", subtype="file_share", files=[clip])
    await world.slack.say(world.main, "later bunu")
    await asyncio.sleep(0.1)
    assert world.prompts == []
    heard.set()
    await until(lambda: len(world.prompts) == 2)
    assert world.prompts[0].startswith("run the tests\n") and "voice.m4a" in world.prompts[0]
    assert world.slack.said("🎙️ run the tests", world.main)


async def test_a_stop_also_drops_a_recording_still_being_read(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = tmp_path / "pid"
    script = f"import os, time; open({str(note)!r}, 'w').write(f'{{os.getpid()}}.'); time.sleep(60)"
    monkeypatch.setattr("saccadi.voice.SCRIPT", script)
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    await world.slack.say(world.main, "", subtype="file_share", files=[clip])
    await world.slack.say(world.main, "next")
    await until(lambda: note.exists() and note.read_text().endswith("."))
    await world.slack.command(world.main, "stop")
    await until(lambda: world.slack.said("⏹️ Stopping"))
    await world.slack.say(world.main, "new")  # does not wait for the dropped recording
    await until(lambda: world.prompts)
    assert world.prompts == ["new"]
    assert not Path(f"/proc/{note.read_text()[:-1]}").exists()


async def test_closing_a_session_ends_a_recording_and_a_reaction_confirms_the_drop(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended: list[str] = []

    async def transcribe(path: Path) -> str:
        listening.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(path.parent.name)
        return ""

    monkeypatch.setattr("saccadi.bridge.voice.transcribe", transcribe)
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    channel = await world.open()
    await until(lambda: world.slack.said("answer: hello", channel))
    await world.idle(channel)
    for end in ("react", "close"):
        listening = asyncio.Event()
        await world.slack.say(channel, "", subtype="file_share", files=[clip])
        await until(listening.is_set)
        if end == "react":
            await world.slack.react(channel, "octagonal_sign")
            await until(lambda: world.slack.said("dropped the message", channel))
        else:
            await world.slack.click(None, "close_session", channel)
            await until(lambda: world.slack.of("conversations.archive"))
    assert ended == [channel, channel]


async def test_a_transcript_that_cannot_be_shown_is_still_a_prompt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def transcribe(path: Path) -> str:
        world.slack.fail["chat.postMessage"] = "ratelimited"
        return "run the tests"

    monkeypatch.setattr("saccadi.bridge.voice.transcribe", transcribe)
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    await world.slack.say(world.main, "", subtype="file_share", files=[clip])
    [prompt] = await until(lambda: world.prompts)
    assert prompt.startswith("run the tests")


async def test_a_recording_that_cannot_be_read_is_not_a_prompt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("saccadi.voice.SCRIPT", "raise SystemExit(1)")
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    await world.slack.say(world.main, "", subtype="file_share", files=[clip])
    await until(lambda: world.slack.said("could not turn the recording into text", world.main))
    await world.slack.say(world.main, "new")
    await until(lambda: world.prompts)
    assert world.prompts == ["new"]


async def test_a_recording_interrupted_by_a_restart_is_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    listening = asyncio.Event()

    async def transcribe(path: Path) -> str:
        listening.set()
        await asyncio.Event().wait()
        return ""

    async def words(path: Path) -> str:
        return "send the report"

    monkeypatch.setattr("saccadi.bridge.voice.transcribe", transcribe)
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    await world.slack.say(world.main, "", subtype="file_share", files=[clip])
    await until(listening.is_set)
    [ts] = world.store._db.execute("select ts from unread").fetchone()
    world.slack.write(world.main, "", subtype="file_share", files=[clip], ts=ts)
    await world.stop()
    monkeypatch.setattr("saccadi.bridge.voice.transcribe", words)
    monkeypatch.setattr("saccadi.app.LOOK_BACK_SECONDS", time.time())
    await world.start()
    [prompt] = await until(lambda: world.prompts)
    assert prompt.startswith("send the report")


async def test_a_recording_that_was_being_read_in_a_crash_is_reported(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    listening = asyncio.Event()

    async def transcribe(path: Path) -> str:
        listening.set()
        await asyncio.Event().wait()
        return ""

    monkeypatch.setattr("saccadi.bridge.voice.transcribe", transcribe)
    clip = {**attached(world, "voice.m4a"), "mimetype": "audio/mp4"}
    await world.slack.say(world.main, "", subtype="file_share", files=[clip])
    await until(listening.is_set)
    await world.crash()
    await world.start()
    await until(lambda: world.slack.said("send your last message again", world.main))
    assert not world.prompts


async def test_a_missing_file_permission_is_explained(world: World) -> None:
    world.slack.may_download = False
    await world.slack.say(world.main, "look", subtype="file_share", files=[attached(world)])
    await until(lambda: world.slack.said("files:read", world.main))
    assert world.prompts == []


async def test_the_token_never_goes_to_another_host(tmp_path: Path) -> None:
    chat = Chat(AsyncWebClient(token="xoxb-test"), OWNER)
    for url in ("https://evil.example/x", "https://files.slack.com.evil.example/x"):
        with pytest.raises(FileError):
            await chat.fetch({"id": "F1", "name": "a", "url_private": url}, tmp_path)


async def test_claude_sends_a_file_to_its_own_channel(world: World) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    (world.root / "alpha/report.txt").write_text("result")
    result = await call(world, "project", "send_file", {"path": "report.txt"})
    assert not result.is_error
    assert world.slack.of("upload")[0]["content"] == "result"
    assert world.slack.of("files.completeUploadExternal")[0]["channel_id"] == channel
    assert (await call(world, "project", "send_file", {"path": "nope.txt"})).is_error


@pytest.mark.parametrize(
    "method", ["https://evil.example/x", "//evil.example/x", "../x", "auth.revoke", "Auth.Revoke"]
)
async def test_the_workspace_tool_only_calls_safe_slack_methods(world: World, method: str) -> None:
    await world.slack.say(world.main, "hello")
    await until(lambda: world.options)
    before = len(world.slack.calls)
    assert (await call(world, "main", "slack_api", {"method": method})).is_error
    assert not [m for m, _ in world.slack.calls[before:] if "chat" not in m]


async def test_the_workspace_tool_calls_slack(world: World) -> None:
    await world.slack.say(world.main, "hello")
    await until(lambda: world.options)
    arguments = json.dumps({"channel": world.main, "topic": "new ghp_" + "a" * 36})
    args = {"method": "conversations.setTopic", "arguments": arguments}
    assert not (await call(world, "main", "slack_api", args)).is_error
    assert world.slack.of("conversations.setTopic", world.main)[0]["topic"] == "new [hidden]"


async def test_a_past_conversation_continues_in_slack_once(world: World) -> None:
    past(world)
    await world.slack.command(world.main, "sessions")
    _, sid = await until(lambda: world.slack.card("take_over"))
    await asyncio.gather(*(world.slack.click(world.main, "take_over", sid) for _ in range(2)))
    await until(lambda: len(world.slack.of("chat.postMessage", world.main)) >= 3)
    [_, row] = world.store.open_sessions()
    assert (row.session_id, row.cwd) == ("old", world.root / "beta")
    assert world.slack.said("last words", row.channel)
    await world.slack.say(row.channel, "go on")
    await until(lambda: world.connected)
    assert world.connected[-1] == (str(world.root / "beta"), "old")


async def test_a_conversation_open_in_a_terminal_is_copied(world: World) -> None:
    past(world)
    world.agents = [{"sessionId": "old", "cwd": str(world.root), "status": "idle"}]
    await world.slack.command(world.main, "resume old")
    await until(lambda: world.slack.said("Go on here"))
    assert world.store.open_sessions()[-1].session_id == "old-copy"
    await world.slack.command(world.main, "resume old")
    await until(lambda: len(world.slack.of("respond")) == 2)
    assert len(world.store.open_sessions()) == 2


async def test_the_owner_hears_about_a_waiting_terminal(world: World) -> None:
    agent = {"sessionId": "t1", "cwd": str(world.root), "name": "job", "status": "busy"}
    world.agents = [agent]
    await asyncio.sleep(0.1)
    world.agents = [{**agent, "status": "waiting"}]
    await until(lambda: world.slack.said("waits for your answer", world.main))
    await asyncio.sleep(0.1)
    assert len(world.slack.of("chat.postMessage", world.main)) == 2


def test_only_long_terminal_work_is_reported_as_done(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(terminal, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    watch = terminal.Watch()
    found = []
    for at, status in [(0, "idle"), (1, "busy"), (10, "idle"), (20, "busy"), (90, "idle")]:
        clock[0] = at
        found.append(len(watch.news([terminal.Live("t", "n", Path(), status)])))
    assert found == [0, 0, 0, 0, 1]


async def test_a_machine_alarm_is_said_once(world: World) -> None:
    world.reading = replace(world.reading, battery=(9, "Discharging"))
    await until(lambda: world.slack.said("battery is at 9%", world.main))
    await asyncio.sleep(0.1)
    told = [d for d in world.slack.of("chat.postMessage", world.main) if "🚨" in d["text"]]
    assert len(told) == 1


async def test_a_planned_prompt_runs_once_when_due(world: World) -> None:
    world.store.add_job(world.main, time.time() - 1, None, "planned")
    await until(lambda: world.slack.said("answer: planned", world.main))
    await asyncio.sleep(0.1)
    assert world.prompts == ["planned"] and not world.store.jobs()


async def test_plans_are_made_listed_and_cancelled(world: World) -> None:
    await world.slack.say(world.main, "hello")
    await until(lambda: world.options)
    late = {"at": "2001-01-01T09:00", "prompt": "x"}
    assert (await call(world, "main", "schedule_prompt", late)).is_error
    plan = {"at": "2099-01-01T09:00", "prompt": "back it up", "repeat_minutes": 1440}
    assert not (await call(world, "main", "schedule_prompt", plan)).is_error
    await world.slack.command(world.main, "schedules")
    await until(lambda: world.slack.said("back it up"))
    await world.slack.command(world.main, f"cancel {world.store.jobs()[0].id}")
    await until(lambda: world.slack.said("The plan is cancelled"))
    assert not world.store.jobs()


async def test_work_for_the_owner_goes_to_their_todos(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = tmp_path / "secrets.env"
    secrets.write_text("SLACK_BOT_TOKEN=xoxb-test\n")
    secrets.chmod(0o600)
    monkeypatch.setattr(config, "SECRETS", secrets)
    await world.slack.say(world.main, "hello")
    await world.open()
    await until(lambda: len(world.options) == 2)
    ask = {"title": "to Vercel\n Sign in"}
    refused = await call(world, "project", "add_todo", ask)
    assert refused.is_error and "not connected" in refused.content[0].text

    secrets.write_text("SLACK_USER_TOKEN=xoxp-test\n")  # without a restart
    own = {"id": "T0", "status": "pending", "source_type": "manual", "title": "[Ev] Doctor"}
    saved = {**own, "id": "T1", "source_type": "message", "title": "🤖 [alpha] Doctor"}
    world.slack.todos = [own, saved]
    for _ in range(2):  # the second time it is already there
        assert not (await call(world, "project", "add_todo", ask)).is_error
    assert not (await call(world, "main", "add_todo", {"title": "Turn the computer on"})).is_error
    titles = [t["title"] for t in world.slack.todos]
    assert titles == [
        "🤖 [general] Turn the computer on",
        "🤖 [alpha] to Vercel Sign in",
        "[Ev] Doctor",
        saved["title"],
    ]

    seen = (await call(world, "project", "list_todos", {})).content[0].text
    world.slack.todos[1]["status"] = "snoozed"  # put off by the owner: still open
    assert "already" in (await call(world, "project", "add_todo", ask)).content[0].text
    assert "Vercel" in seen and "Turn the computer" not in seen and "Doctor" not in seen
    assert "Doctor" not in (await call(world, "main", "list_todos", {})).content[0].text
    assert (await call(world, "main", "finish_todo", {"id": "T0"})).is_error
    assert not (await call(world, "main", "finish_todo", {"id": seen.split()[0]})).is_error
    assert [t["status"] for t in world.slack.todos] == ["pending", "completed"] + ["pending"] * 2
    # Needed once more after the owner did it: a new one.
    assert not (await call(world, "project", "add_todo", ask)).is_error
    assert len(world.slack.todos) == 5


async def test_a_usage_limit_plans_the_rest_of_the_work(world: World) -> None:
    await world.slack.say(world.main, "limit")
    await until(lambda: world.slack.said("I go on by myself", world.main))
    [job] = world.store.jobs()
    assert (job.due_at, job.prompt) == (RESETS + 60, session.CONTINUE)


async def test_long_work_ends_with_a_mention(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "NOTIFY_SECONDS", 0.0)
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("✅ Done: answer: hello", world.main))
    world.texts["report"] = "## **Test** passed: a < b\n\nDetails"
    await world.slack.say(world.main, "say report")
    mention = f"<@{OWNER}> ✅ Done: Test passed: a &lt; b"
    await until(lambda: mention in [d["text"] for d in world.slack.of("chat.postMessage")])


async def test_long_work_without_an_answer_does_not_repeat_the_last_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "NOTIFY_SECONDS", 0.0)
    world.texts["nothing"] = ""
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("✅ Done: answer: hello", world.main))
    await world.slack.say(world.main, "say nothing")
    await until(
        lambda: f"<@{OWNER}> ✅ Done" in [d["text"] for d in world.slack.of("chat.postMessage")]
    )


async def test_the_stop_button_stops_only_its_own_turn(world: World) -> None:
    channel = await world.open(task="wait")
    _, old = await until(lambda: world.slack.card("stop_turn", channel))
    await until(lambda: world.prompts == ["wait"])
    await world.slack.click(channel, "stop_turn", old, user="U0OTHER")
    await world.slack.click(channel, "stop_turn", old)
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    await world.idle(channel)
    await world.slack.say(channel, "wait")
    await until(lambda: world.prompts == ["wait", "wait"])
    world.slack.calls = [c for c in world.slack.calls if c[0] != "respond"]
    await world.slack.click(channel, "stop_turn", old)
    [notice] = await until(lambda: world.slack.of("respond"))
    assert notice["response_type"] == "ephemeral" and not notice["replace_original"]
    await world.slack.say(channel, "go on")  # reaches the turn, which still runs
    await until(lambda: world.slack.said("answer: go on", channel))


@pytest.mark.parametrize("end", ["stop", "steer", "crash", "restart"])
async def test_the_stop_button_goes_with_the_turn(
    world: World, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setattr(session, "STATUS_SECONDS", 0.02)
    monkeypatch.setattr(session, "CLOCK_SECONDS", 0.0)
    channel = await world.open(task="crash" if end == "crash" else "wait")
    await until(lambda: world.slack.card("stop_turn", channel))
    if end != "crash":
        await until(lambda: world.slack.of("chat.update", channel))
        assert "stop_turn" in str(world.slack.of("chat.update", channel)[-1]["blocks"])
    if end == "stop":
        await world.slack.command(channel, "stop")
    elif end == "steer":
        await world.slack.say(channel, "go on")
    elif end == "restart":
        await world.stop()
    ended = ("Done", "Stopped", "Cut off", "ended", "was closed")
    await until(
        lambda: any(w in d["text"] for d in world.slack.of("chat.update", channel) for w in ended)
    )
    await asyncio.sleep(0.1)
    assert "stop_turn" not in str(world.slack.of("chat.update", channel)[-1]["blocks"])


async def test_the_status_shows_a_command_that_keeps_running(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "STATUS_SECONDS", 0.02)
    channel = await world.open(task="slow tool")
    await until(lambda: world.slack.said("• Bash make all", channel))
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    await asyncio.sleep(0.1)
    assert "Stopped" in world.slack.of("chat.update", channel)[-1]["text"]


async def test_reactions_stop_and_repeat(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.react(channel, "octagonal_sign", user="U0OTHER")
    assert not world.slack.said("Stopped", channel)
    await world.slack.react(channel, "octagonal_sign")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    audited = world.store._db.execute("select channel from audit where action = 'stop'").fetchall()
    assert audited == [(channel,)]
    await world.slack.react(channel, "repeat")
    await until(lambda: world.prompts == ["wait", "wait"])


async def test_the_home_tab_opens_a_session_through_the_form(world: World) -> None:
    past(world)
    await world.slack.open_home(user="U0OTHER")
    await world.slack.open_home()
    [shown] = await until(lambda: world.slack.of("views.publish"))
    assert shown["user_id"] == OWNER
    assert all(text in str(shown) for text in ("Old work", "Disk: 500 GB", world.main))
    await world.slack.click(None, "new_form", "new")
    [opened] = await until(lambda: world.slack.of("views.open"))
    assert "alpha" in str(opened) and ".hidden" not in str(opened)
    menus = [b["element"] for b in opened["view"]["blocks"] if b["block_id"] != "task"]
    assert [m["show_search_input"] for m in menus] == [True, True]
    values = {
        "project": {"project": {"selected_option": {"value": "alpha"}}},
        "task": {"task": {"value": "from the form"}},
        "model": {"model": {"selected_option": {"value": "haiku"}}},
    }
    await world.slack.submit(values, user="U0OTHER")
    await world.slack.submit(values)
    await until(lambda: "from the form" in world.prompts)
    assert world.options[-1].model == "haiku" and len(world.store.open_sessions()) == 2


async def test_a_session_is_closed_from_the_home_tab(world: World) -> None:
    channel = await world.open()
    await world.slack.click(None, "close_session", channel)
    await until(lambda: world.slack.of("conversations.archive", channel))
    await until(lambda: world.slack.of("views.publish"))


async def test_changes_are_sent_as_a_diff(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def git(*command: str, cwd: Path | None = None) -> tuple[int, str]:
        assert cwd == world.root / "alpha"
        return 0, "+line" if "diff" in command else "## branch\n M a.py"

    channel = await world.open()
    monkeypatch.setattr("saccadi.commands.machine.run", git)
    await world.slack.command(channel, "diff")
    await until(lambda: world.slack.said("M a.py"))
    assert world.slack.of("upload")[0]["content"] == "+line"


def test_a_first_release_database_is_upgraded(tmp_path: Path) -> None:
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute(
        "create table sessions (channel text primary key, kind text not null, name text not null, "
        "cwd text not null, session_id text, opened_at text not null, closed_at text)"
    )
    old.execute("insert into sessions values ('C1','main','m','/x','s1','2026',null)")
    old.commit()
    old.close()
    for _ in range(2):  # the second start finds the new columns in place
        store = Store(tmp_path / "old.db")
        assert store.open_sessions() == [Row("C1", "main", "m", Path("/x"), "s1")]
        store.close()


def test_missed_repeats_do_not_pile_up() -> None:
    store = Store(":memory:")
    store.add_job("C1", 1000.0, 10, "x")
    store.finish_job(store.jobs()[0], 5000.0)
    assert store.jobs()[0].due_at == 5200.0


def test_a_plan_time_is_local_and_in_the_future() -> None:
    assert tools.when("2099-01-01T09:00", 0.0) > 0
    with pytest.raises(tools.ToolError):
        tools.when("tomorrow", 0.0)


def test_every_session_knows_the_owner_is_away() -> None:
    assert "send_file" in bridge.IN_SLACK and "NOT at" in bridge.IN_SLACK
