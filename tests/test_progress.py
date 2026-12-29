"""What the status message shows of running work, with frames as Claude Code 2.1.355 sends them."""

from typing import Any

import pytest
from claude_agent_sdk._internal.message_parser import parse_message
from conftest import World, until

from saccadi import progress, session

TOKEN = "ghp_" + "a" * 36
ENDS: list[tuple[str, dict[str, Any]]] = [
    ("task_notification", {"status": "completed", "output_file": "", "summary": "ok"}),
    ("task_updated", {"patch": {"status": "killed"}}),
]


def task(subtype: str, number: str, **fields: Any) -> Any:
    frame = {"type": "system", "subtype": subtype, "task_id": number, "uuid": "u"}
    return parse_message({**frame, "session_id": "sid-1", **fields})


def started(number: str, description: str, kind: str = "local_agent") -> Any:
    return task("task_started", number, description=description, task_type=kind)


def works(number: str, tool: str, doing: str) -> Any:
    return task("task_progress", number, description=doing, last_tool_name=tool, usage={})


def background(**tasks: str) -> Any:
    listed = [{"task_id": n, "description": d} for n, d in tasks.items()]
    return parse_message({"type": "system", "subtype": "background_tasks_changed", "tasks": listed})


def says(block: dict[str, Any], parent: str | None = None) -> Any:
    message = {"model": "fake", "content": [block]}
    return parse_message({"type": "assistant", "message": message, "parent_tool_use_id": parent})


def uses(tool: str, data: dict[str, Any]) -> Any:
    return says({"type": "tool_use", "id": "t", "name": tool, "input": data})


def shown(messages: list[Any]) -> list[str]:
    seen = progress.Progress()
    for message in messages:
        seen.hear(message)
    return seen.text().splitlines()


@pytest.fixture
async def watched(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(session, "STATUS_SECONDS", 0.02)
    await world.slack.say(world.main, "watch")
    await until(lambda: world.prompts == ["watch"])
    return world


def send(world: World, *messages: Any) -> None:
    for message in messages:
        world.during.put_nowait(message)


def status(world: World) -> str:
    edits = world.slack.of("chat.update", world.main)
    return str(edits[-1]["blocks"][0]["text"]["text"]) if edits else ""


@pytest.mark.parametrize(("end", "fields"), ENDS)
async def test_a_running_subagent_is_shown_with_its_latest_tool_until_it_ends(
    watched: World, end: str, fields: dict[str, Any]
) -> None:
    send(watched, started("a1", "first job"), started("b1", "make", "local_bash"))
    await until(lambda: "🤖 first job" in status(watched))
    send(watched, works("a1", "Read", "Reading a.py"), works("a1", "Bash", "Running tests"))
    send(watched, says({"type": "text", "text": "words of a subagent"}, parent="t"))
    await until(lambda: status(watched).endswith("🤖 first job · Bash Running tests"))
    assert "make" not in status(watched)
    send(watched, task(end, "a1", **fields))
    await until(lambda: "🤖" not in status(watched))
    send(watched, None)
    await until(lambda: watched.slack.said("✅ Done", watched.main))
    assert not watched.slack.said("words of a subagent")


async def test_nothing_is_left_in_the_status_when_the_turn_ends(watched: World) -> None:
    send(watched, started("a1", "front"), started("a2", "back"), background(a2="back"))
    send(watched, uses("Bash", {"command": "make"}))
    await until(lambda: "• Bash make" in status(watched) and "🤖 front" in status(watched))
    send(watched, None)
    await until(lambda: "✅ Done" in status(watched))
    assert "🤖" not in status(watched) and "make" not in status(watched)
    await watched.slack.say(watched.main, "watch")
    await until(lambda: "🤖 back" in status(watched))  # this one does still run
    assert "🤖 front" not in status(watched) and "make" not in status(watched)
    send(watched, None)


def test_many_subagents_are_bounded_and_the_rest_is_counted() -> None:
    lines = shown([started(f"a{n}", f"job {n}") for n in range(7)])
    assert lines == [*(f"🤖 job {n}" for n in range(5)), "… and 2 more agents"]


def test_the_fullest_status_fits_a_slack_section_and_hides_tokens() -> None:
    wide = "&\n" * 300
    messages = [uses("Bash", {"command": wide}) for _ in range(20)]
    for n in range(20):
        messages += [started(f"a{n}", wide), works(f"a{n}", "Bash", wide)]
    text = "\n".join(shown(messages))
    assert len(text) < 2900 and len(text.splitlines()) == 12
    assert "&" not in text.replace("&amp;", "")  # no entity is cut in half
    for start in range(0, progress.LINE_LENGTH, 10):  # wherever the cut falls
        secret = "x" * start + " " + TOKEN
        work = [started("a", secret), works("a", "Bash", secret), uses("Bash", {"command": secret})]
        assert "ghp_" not in "\n".join(shown(work))
