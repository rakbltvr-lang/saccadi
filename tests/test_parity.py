"""What the terminal has beyond prompts: background jobs, rewind, shell and export."""

import asyncio
import json
import os
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock
from conftest import FakeClaude, World, until

from saccadi import cards, commands, machine, session, terminal


def jobs(**running: str) -> SystemMessage:
    tasks = [{"task_id": number, "description": what} for number, what in running.items()]
    return SystemMessage("background_tasks_changed", {"tasks": tasks})


def said(kind: str, number: str, text: str) -> Any:
    return SimpleNamespace(
        type=kind, uuid=number, message={"content": [{"type": "text", "text": text}]}
    )


async def first_turn(world: World) -> None:
    await world.slack.say(world.main, "first")
    await until(lambda: world.slack.said("✅ Done", world.main))
    await world.idle(world.main)


async def test_the_news_of_a_background_job_arrives_without_a_prompt(world: World) -> None:
    await first_turn(world)
    world.unasked.put_nowait(jobs(b1="render"))
    world.unasked.put_nowait(jobs())
    world.unasked.put_nowait(AssistantMessage([TextBlock("render ready")], "fake"))
    await until(lambda: world.slack.said("render ready", world.main))
    assert world.slack.said("goes on by itself", world.main)
    world.unasked.put_nowait(ResultMessage("success", 1, 1, False, 1, "sid-1"))
    await until(lambda: world.slack.said("<@U0OWNER> ✅ Done", world.main))
    await world.slack.say(world.main, "later")
    await until(lambda: world.slack.said("answer: later", world.main))


async def test_a_stop_reaches_a_turn_that_claude_started(world: World) -> None:
    await first_turn(world)
    world.unasked.put_nowait(AssistantMessage([TextBlock("background jobs")], "fake"))
    await until(lambda: world.slack.said("background jobs", world.main))
    _, turn = await until(lambda: world.slack.card("stop_turn", world.main))
    await world.slack.click(world.main, "stop_turn", turn)
    await until(
        lambda: world.store._db.execute("select 1 from audit where action = 'stop'").fetchall()
    )
    world.unasked.put_nowait(ResultMessage("success", 1, 1, False, 1, "sid-1"))
    await until(lambda: world.slack.said("⏹️ Stopped.", world.main))
    assert "stop_turn" not in str(world.slack.of("chat.update", world.main)[-1]["blocks"])


async def test_the_old_button_stops_claudes_turn_while_a_message_joins_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await first_turn(world)
    world.unasked.put_nowait(AssistantMessage([TextBlock("background jobs")], "fake"))
    await until(lambda: world.slack.said("background jobs", world.main))
    _, turn = await until(lambda: world.slack.card("stop_turn", world.main))
    joining, may_join = asyncio.Event(), asyncio.Event()
    edit = session.Session._edit_status

    async def slow(self: session.Session, text: str, ts: str = "") -> None:
        if "joined" in text:
            joining.set()
            await may_join.wait()
        await edit(self, text, ts)

    monkeypatch.setattr(session.Session, "_edit_status", slow)
    await world.slack.say(world.main, "this came too")
    await until(joining.is_set)
    await world.slack.click(world.main, "stop_turn", turn)
    await until(
        lambda: world.store._db.execute("select 1 from audit where action = 'stop'").fetchall()
    )
    may_join.set()
    await until(lambda: world.slack.said("⏹️ Stopped.", world.main))
    assert "this came too" not in world.prompts


async def test_a_stop_while_a_message_waits_for_a_slot_still_ends_claudes_turn(
    world: World,
) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    world.unasked.put_nowait(AssistantMessage([TextBlock("background jobs")], "fake"))
    await until(lambda: world.slack.said("background jobs", channel))
    busy = [await world.open(task="wait") for _ in range(2)]  # both slots
    await until(lambda: world.prompts.count("wait") == 2)
    await world.slack.say(channel, "waiting")
    await until(lambda: world.slack.said("I start when there is room", channel))
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopping."))
    await world.slack.click(None, "close_session", busy[0])
    await until(lambda: world.slack.of("conversations.archive"))
    world.unasked.put_nowait(ResultMessage("error", 1, 1, True, 1, "sid-1"))
    await until(lambda: world.slack.said("⏹️ Stopped. ·", channel))
    assert not world.slack.said("⚠️ Error", channel) and "waiting" not in world.prompts


async def test_a_background_job_keeps_the_process_and_can_be_stopped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "IDLE_SECONDS", 0.05)
    world.unasked.put_nowait(jobs(b1="render"))
    await first_turn(world)
    await world.slack.command(world.main, "tasks")
    _, number = await until(lambda: world.slack.card("stop_task"))
    assert world.disconnected == 0
    await world.slack.click(world.main, "stop_task", number)
    await until(lambda: world.slack.said("Background job stopped", world.main))
    assert world.withdrawn == ["b1"]
    world.unasked.put_nowait(jobs())
    await until(lambda: world.disconnected == 1)
    assert not world.slack.said("and its background jobs with it")


async def test_a_background_job_lost_with_its_process_is_reported(world: World) -> None:
    await first_turn(world)
    world.unasked.put_nowait(jobs(b1="render"))
    world.unasked.put_nowait(None)
    await world.slack.say(world.main, "meanwhile")
    await until(lambda: world.slack.said("and its background jobs with it: render", world.main))
    await until(lambda: world.slack.said("answer: meanwhile", world.main))
    assert len(world.connected) == 2


async def test_claudes_own_turn_that_dies_is_reported(world: World) -> None:
    await first_turn(world)
    world.unasked.put_nowait(AssistantMessage([TextBlock("background jobs")], "fake"))
    world.unasked.put_nowait(None)
    await until(lambda: world.slack.said("went on with was cut off", world.main))
    assert "stop_turn" not in str(world.slack.of("chat.update", world.main)[-1]["blocks"])
    await world.slack.command(world.main, "status")
    await until(lambda: world.slack.said("idle"))


async def test_a_subagents_words_do_not_start_a_turn(world: World) -> None:
    await first_turn(world)
    world.unasked.put_nowait(AssistantMessage([TextBlock("x")], "fake", parent_tool_use_id="t"))
    world.unasked.put_nowait(jobs())
    await until(world.unasked.empty)
    assert not world.slack.said("goes on by itself")


async def test_a_stop_takes_back_a_message_sent_while_claudes_words_are_posted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await first_turn(world)
    posting, may_post = asyncio.Event(), asyncio.Event()

    async def show(self: session.Session, text: str) -> None:
        posting.set()
        await may_post.wait()

    monkeypatch.setattr(session.Session, "_show", show)
    world.unasked.put_nowait(AssistantMessage([TextBlock("long")], "fake"))
    await until(posting.is_set)
    await world.slack.say(world.main, "delete it all")
    await asyncio.sleep(0.05)
    await world.slack.command(world.main, "stop")
    await until(lambda: world.slack.said("⏹️ Stopping."))
    may_post.set()
    world.unasked.put_nowait(ResultMessage("success", 1, 1, False, 1, "sid-1"))
    await until(lambda: world.slack.said("⏹️ Stopped.", world.main))
    await world.slack.say(world.main, "new")
    await until(lambda: "new" in world.prompts)
    assert "delete it all" not in world.prompts


async def test_the_start_of_a_compacted_conversation_is_not_offered(world: World) -> None:
    world.conversation = [
        said("user", "s", "This session is being continued from a previous conversation"),
        said("user", "u1", "first"),
        said("assistant", "a1", "okay"),
        said("user", "u2", "later"),
    ]
    assert [(s.number, s.before) for s in await terminal.said("sid-1")] == [("u2", "a1")]


async def test_a_failed_rewind_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(self: FakeClaude, number: str) -> None:
        raise RuntimeError("timeout")

    monkeypatch.setattr(FakeClaude, "rewind_files", broken)
    await first_turn(world)
    world.conversation = [said("user", "u1", "one"), said("assistant", "a1", "okay")]
    await world.slack.click(world.main, "rewind", "u1")
    await until(lambda: world.slack.said("The session failed: timeout", world.main))
    assert world.store.open_sessions()[0].session_id == "sid-1"


async def test_rewind_undoes_a_message_and_survives_a_restart(world: World) -> None:
    await first_turn(world)
    world.conversation = [
        said("user", "u1", "one"),
        said("assistant", "a1", "okay"),
        said("user", "n1", "<task-notification>x</task-notification>"),
        said("user", "u2", "two"),
        said("assistant", "a2", "fine"),
    ]
    world.checkpoints = {"u2"}
    await world.slack.command(world.main, "rewind")
    assert await until(lambda: world.slack.card("rewind")) == ("", "u2")
    assert not world.slack.said("task-notification")
    await world.slack.click(world.main, "rewind", "u2")
    await until(lambda: world.slack.said("back before this message of yours: _two_", world.main))
    assert world.rewound == ["u2"]
    await world.slack.command(world.main, "fork")  # its copy would hold what was undone
    await until(lambda: world.slack.said("You rewound the conversation"))
    await world.stop()
    await world.start()
    await world.slack.say(world.main, "new")
    await until(lambda: world.slack.said("answer: new", world.main))
    assert world.options[-1].extra_args["resume-session-at"] == "a1"
    assert world.options[-1].resume == "sid-1"
    await world.slack.command(world.main, "effort low")
    await until(lambda: world.slack.said("*low* applies"))
    await world.slack.say(world.main, "newer")
    await until(lambda: world.slack.said("answer: newer", world.main))
    assert "resume-session-at" not in world.options[-1].extra_args


async def test_rewind_to_the_first_message_starts_over_and_says_when_files_stay(
    world: World,
) -> None:
    await first_turn(world)
    world.conversation = [said("user", "u1", "one"), said("assistant", "a1", "okay")]
    await world.slack.click(world.main, "rewind", "u1")
    await until(lambda: world.slack.said("they stay as they are", world.main))
    assert world.store.open_sessions()[0].session_id is None
    await world.slack.click(world.main, "rewind", "u1")
    await until(lambda: world.slack.said("no longer in the conversation", world.main))


async def test_rewind_waits_for_the_running_work(world: World) -> None:
    await first_turn(world)
    world.conversation = [said("user", "u1", "one")]
    await world.slack.say(world.main, "wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.click(world.main, "rewind", "u1")
    await until(lambda: world.slack.said("First stop the running work", world.main))


async def test_the_owners_shell_command_runs_in_the_folder_and_claude_learns_it(
    world: World,
) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("answer: hello", channel))
    await world.slack.say(channel, "!sh echo “a  b” &gt; not.txt; cat not.txt; ls nope; exit 3")
    await until(lambda: world.slack.said("Exit code 3", channel))
    assert world.slack.said("a  b", channel) and world.slack.said("nope", channel)
    assert (world.root / "alpha/not.txt").read_text() == "a  b\n"
    await world.slack.say(channel, "!compact")
    await world.slack.say(channel, "fix it")
    await until(lambda: world.prompts[-1].startswith("fix it"))
    assert world.prompts[-2] == "/compact"
    assert "Exit code 3" in world.prompts[-1] and "<shell-output>" in world.prompts[-1]


async def test_a_shell_command_that_hangs_is_ended_with_its_children(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commands, "SHELL_SECONDS", 1)
    sleep = f"sleep 47.{os.getpid()}"  # test runs side by side must not see each other's
    await world.slack.say(world.main, f"!sh echo before; {sleep} & echo later")
    await until(lambda: world.slack.said("Not finished in", world.main))
    assert world.slack.said("later", world.main)
    code, _ = await machine.run("pgrep", "-f", f"^{sleep}")
    assert code == 1


async def test_endless_output_is_cut(world: World) -> None:
    await world.slack.say(world.main, "!sh yes")
    await until(lambda: world.slack.said("The output was too long", world.main))


async def test_export_sends_the_conversation(world: World) -> None:
    await first_turn(world)
    summary = said("user", "s", "This session is being continued: summary")
    world.conversation = [summary, said("user", "u1", "one"), said("assistant", "a1", "okay")]
    await world.slack.say(world.main, "!export")
    [sent] = await until(lambda: world.slack.of("upload"))
    assert "summary" in sent["content"] and "## You\n\none\n\n## Claude\n\nokay" in sent["content"]


def test_a_file_name_that_slack_made_a_link_stays_a_name() -> None:
    assert cards.from_slack("<http://main.py|main.py> and <https://a.dev/x|x>") == (
        "main.py and https://a.dev/x"
    )


async def test_the_screens_the_terminal_has_for_settings(world: World) -> None:
    home, project = terminal.HOME / ".claude", world.root / "alpha/.claude"
    for folder in (home, project):
        folder.mkdir(parents=True)
    hook = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard"}]}]}
    token = "xoxb-" + "1" * 20
    settings = {"env": {"X": "private-value"}, "permissions": {"deny": [token]}, "hooks": hook}
    (home / "settings.json").write_text(json.dumps(settings))
    (project / "settings.local.json").write_text(
        '{"permissions": {"allow": ["Bash(ls:*)"]}, "disableAllHooks": true}'
    )
    (home / "CLAUDE.md").write_text("private instructions")
    (world.root / "alpha/CLAUDE.md").write_text("x" * 10)
    (world.root / "secret").write_text("password")
    (world.root / "alpha/CLAUDE.local.md").symlink_to(world.root / "secret")
    channel = await world.open()
    await until(lambda: world.slack.said("answer: hello", channel))
    for command, shown in {
        "permissions": "allow: Bash(ls:*)",
        "hooks": "PreToolUse Bash: guard",
        "memory": "alpha/CLAUDE.md",
        "skills": "!e2e",
    }.items():
        await world.slack.say(channel, f"!{command}")
        await until(lambda text=shown: world.slack.said(text, channel))  # type: ignore[misc]
    assert world.slack.said("disableAllHooks: true", channel)
    assert not world.slack.said("CLAUDE.local.md")
    assert not world.slack.said(token) and not world.slack.said("private-value")
    await world.slack.say(channel, "!memory 1")
    [sent] = await until(lambda: world.slack.of("upload"))
    assert sent["content"] == "private instructions"
    await world.slack.say(channel, "!memory 9")
    await until(lambda: world.slack.said("There is no such file", channel))


async def test_plan_with_a_task_starts_it_in_plan_mode(world: World) -> None:
    await world.slack.say(world.main, "!plan move it")
    await until(lambda: world.prompts == ["move it"])
    assert world.options[-1].permission_mode == "plan"


async def test_a_rewind_is_refused_as_soon_as_claude_goes_on(world: World) -> None:
    await first_turn(world)
    world.conversation = [said("user", "u1", "one")]
    world.unasked.put_nowait(SystemMessage("init", {"session_id": "sid-1"}))
    await until(lambda: world.slack.said("goes on by itself", world.main))
    await world.slack.click(world.main, "rewind", "u1")
    await until(lambda: world.slack.said("First stop the running work", world.main))
    await world.slack.say(world.main, "this came too")
    await until(lambda: world.slack.said("Your message joined the work", world.main))


def server(name: str, status: str = "connected", **more: Any) -> dict[str, Any]:
    return {"name": name, "status": status, **more}


async def mcp(world: World, text: str = "mcp") -> dict[str, Any]:
    """The answer to the command, by itself."""
    world.slack.calls.clear()
    await world.slack.command(world.main, text)
    [answer] = await until(lambda: world.slack.of("respond"))
    return dict(answer)


async def test_mcp_lists_the_servers_without_their_secrets(world: World) -> None:
    token = "xoxb-" + "1" * 20
    url = "https://a.dev/mcp?key=inaddress"
    config = {"type": "http", "url": url, "headers": {"Authorization": "Bearer inheader"}}
    error = f"<b> {token} {url} inheader " + "x" * 1000
    world.mcp = [
        server("bridge", tools=[{"name": "send_file"}, {"name": "slack_api"}]),
        server("web", "failed", error=error, config=config),
        server("docs", "needs-auth"),
        server("old", "disabled"),
    ]
    answer = await mcp(world)  # wakes the session, which no message has started yet
    shown = json.dumps(answer, ensure_ascii=False)
    assert (
        "*bridge* · 🟢 connected · 2 tools" in shown and "&lt;b&gt;" in shown and "`/mcp`" in shown
    )
    assert not any(secret in shown for secret in (token, "a.dev", "inaddress", "inheader"))
    assert "x" * 300 not in shown
    buttons = [
        (b["action_id"], b["value"])
        for block in answer["blocks"]
        for b in [
            *block.get("elements", []),
            *([block["accessory"]] if "accessory" in block else []),
        ]
    ]
    assert buttons == [
        ("mcp_reconnect", "web"),
        ("mcp_off", "web"),
        ("mcp_reconnect", "docs"),
        ("mcp_off", "docs"),
        ("mcp_on", "old"),
    ]


async def test_mcp_buttons_reconnect_and_turn_a_server_off_and_on(world: World) -> None:
    world.mcp = [server("web", "failed")]
    await first_turn(world)
    for action, call, state in (
        ("mcp_reconnect", "reconnect", "connected"),
        ("mcp_off", False, "off"),
        ("mcp_on", True, "connected"),
    ):
        world.slack.calls.clear()
        await world.slack.click(world.main, action, "web")
        await until(lambda text=state: world.slack.said(text, world.main))  # type: ignore[misc]
        assert world.mcp_calls[-1] == ("web", call)
    world.mcp_error = "refused <https://a.dev/inaddress>"
    await world.slack.click(world.main, "mcp_reconnect", "web")
    await until(lambda: world.slack.said("refused &lt;", world.main))
    assert not world.slack.said("inaddress")


async def test_the_bridges_own_server_and_unknown_ones_are_not_switched(world: World) -> None:
    world.mcp = [server("bridge")]
    await world.slack.click(world.main, "mcp_off", "bridge")
    await until(lambda: world.slack.said("cannot send you files", world.main))
    await world.slack.click(world.main, "mcp_off", "web")
    await until(lambda: world.slack.said("This server is gone", world.main))
    assert world.mcp_calls == []


async def test_a_long_mcp_list_fits_into_a_message_and_can_be_searched(world: World) -> None:
    world.mcp = [server(f"s{number}", "failed") for number in range(60)] + [server("n" * 3000)]
    await first_turn(world)
    answer = await mcp(world)
    assert len(answer["blocks"]) <= 50 and "37 more servers" in str(answer["blocks"][-1])
    assert "*s59*" in str(await mcp(world, "mcp S59"))
    [block] = (await mcp(world, "mcp nnn"))["blocks"]
    assert len(block["accessory"]["value"]) <= 2000 and len(block["text"]["text"]) <= 3000
    assert "no such MCP server" in (await mcp(world, "mcp zzz"))["text"]
