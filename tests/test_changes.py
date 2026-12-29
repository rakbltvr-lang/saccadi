"""The buttons under the notice that long work in a project changed files."""

import asyncio
import itertools
import subprocess
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ResultMessage, SystemMessage
from conftest import OWNER, World, until

from saccadi import app, machine, session


def git(folder: Path, *command: str) -> None:
    name = ("-c", "user.name=t", "-c", "user.email=t@t")
    subprocess.run(["/usr/bin/git", *name, *command], cwd=folder, check=True)  # noqa: S603


@pytest.fixture
def repo(world: World, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(session, "NOTIFY_SECONDS", 0.0)
    folder = world.root / "alpha"
    git(folder, "init", "-q")
    (folder / "a.py").write_text("old\n")
    git(folder, "add", "a.py")
    git(folder, "commit", "-qm", "first")
    return folder


def mentions(world: World, channel: str) -> list[dict[str, Any]]:
    posts = world.slack.of("chat.postMessage", channel)
    return [p for p in posts if p["text"].startswith(f"<@{OWNER}> ✅ Done")]


async def work(world: World, change: Any = None) -> tuple[str, dict[str, Any]]:
    """A turn that changes the folder in its middle, and the notice about its end."""
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await asyncio.sleep(0.2)  # as long as Claude needs at the very least before its first edit
    if change:
        change()
    await world.slack.say(channel, "go on")
    [mention] = await until(lambda: mentions(world, channel))
    return channel, mention


def buttons(mention: dict[str, Any]) -> list[str]:
    blocks = mention.get("blocks") or []
    return [e["action_id"] for b in blocks for e in b.get("elements", [])]


@pytest.mark.parametrize("kind", ["edit", "new", "delete", "commit", "again", "untracked"])
async def test_changed_files_bring_the_buttons(world: World, repo: Path, kind: str) -> None:
    (repo / "new folder").mkdir()
    note = repo / "new folder/é.txt"
    if kind == "again":
        (repo / "a.py").write_text("changed before\n")
    if kind == "untracked":
        note.write_text("one")

    def change() -> None:
        if kind in ("edit", "again"):
            (repo / "a.py").write_text("brand new\n")
        elif kind == "delete":
            (repo / "a.py").unlink()
        elif kind == "commit":
            (repo / "a.py").write_text("new\n")
            git(repo, "commit", "-qam", "two")
        else:
            note.write_text("one two")

    _, mention = await work(world, change)
    assert buttons(mention) == ["show_diff", "ship"]
    assert mention["text"] in str(mention["blocks"])


async def test_no_buttons_when_nothing_changed(world: World, repo: Path) -> None:
    (repo / "a.py").write_text("changed before\n")
    _, mention = await work(world)
    assert not mention.get("blocks")


async def test_no_buttons_outside_a_repository(world: World, repo: Path) -> None:
    (repo / ".git").rename(world.root / ".git-away")
    _, mention = await work(world, lambda: (repo / "b.py").write_text("x"))
    assert not mention.get("blocks")


async def test_the_main_session_gets_no_buttons(world: World, repo: Path) -> None:
    git(world.root, "init", "-q")
    await world.slack.say(world.main, "wait")
    await until(lambda: world.prompts)
    await asyncio.sleep(0.2)
    (world.root / "b.py").write_text("x")
    await world.slack.say(world.main, "go on")
    [mention] = await until(lambda: mentions(world, world.main))
    assert not mention.get("blocks")


@pytest.mark.parametrize("way", ["raises", "hangs"])
async def test_a_git_that_fails_delays_and_loses_nothing(
    world: World, repo: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    monkeypatch.setattr(session, "CHANGES_SECONDS", 0.1)

    async def broken(*command: str, cwd: Path | None = None) -> tuple[int, str]:
        if way == "raises":
            raise OSError("too many open files")
        await asyncio.Event().wait()
        return 0, ""

    monkeypatch.setattr(machine, "run", broken)
    _, mention = await work(world)
    assert not mention.get("blocks")


async def test_closing_during_the_comparison_keeps_the_notice(
    world: World, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looks: list[Path] = []

    async def slow(cwd: Path) -> str | None:
        looks.append(cwd)
        if len(looks) > 1:
            await asyncio.Event().wait()
        return "before"

    monkeypatch.setattr(machine, "git_state", slow)
    channel = await world.open()
    await until(lambda: len(looks) == 2)
    await world.stop()
    assert len(mentions(world, channel)) == 1


async def test_the_buttons_act_on_the_present_state(world: World, repo: Path) -> None:
    channel, mention = await work(world, lambda: (repo / "a.py").write_text("new\n"))
    value = mention["blocks"][-1]["elements"][0]["value"]
    (repo / "a.py").write_text("newer\n")
    ship = app.REACTION_PROMPTS["rocket"]
    for action in ("show_diff", "ship"):
        await world.slack.click(channel, action, value, user="U0OTHER")
    await world.idle(channel)
    assert not world.slack.of("upload") and ship not in world.prompts
    await world.slack.click(channel, "show_diff", value)
    [sent] = await until(lambda: world.slack.of("upload"))
    assert "+newer" in sent["content"]
    await until(lambda: world.slack.said("M a.py", channel))
    await world.slack.click(channel, "ship", value)
    await until(lambda: ship in world.prompts)


@pytest.mark.parametrize("gap", ["none", "running", "ended", "restart"])
async def test_a_double_press_commits_once(world: World, repo: Path, gap: str) -> None:
    channel, mention = await work(world, lambda: (repo / "a.py").write_text("new\n"))
    value = mention["blocks"][-1]["elements"][1]["value"]
    await world.idle(channel)
    ship = app.REACTION_PROMPTS["rocket"]
    if gap == "none":
        await asyncio.gather(*(world.slack.click(channel, "ship", value) for _ in range(2)))
    else:
        world.stuck = gap == "running"
        await world.slack.click(channel, "ship", value)
        await until(lambda: ship in world.prompts)
        if gap != "running":
            await world.idle(channel)
        if gap == "restart":
            await world.stop()
            await world.start()
        # Another notice's button, while the work it asks for still runs.
        await world.slack.click(channel, "ship", "other" if gap == "running" else value)
    await until(lambda: world.slack.said("already started", channel))
    await until(lambda: ship in world.prompts)  # the refusal can come first
    if gap != "running":
        await world.idle(channel)
    assert world.prompts.count(ship) == 1


async def test_work_that_claude_started_brings_the_buttons_when_it_was_long(
    world: World, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open()
    await until(lambda: mentions(world, channel))
    for number, seconds in enumerate((0.0, 60.0), 2):
        monkeypatch.setattr(session, "NOTIFY_SECONDS", seconds)
        world.unasked.put_nowait(SystemMessage("init", {"session_id": "sid-1"}))
        await asyncio.sleep(0.3)
        (repo / "a.py").write_text(f"{seconds}\n")
        world.unasked.put_nowait(ResultMessage("success", 1, 1, False, 1, "sid-1"))
        found = await until(lambda n=number: len(m := mentions(world, channel)) == n and m)  # type: ignore[misc]
        assert buttons(found[-1]) == ([] if seconds else ["show_diff", "ship"])


async def test_a_stop_while_git_looks_leaves_no_buttons(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "NOTIFY_SECONDS", 0.0)
    looking, may_look, looks = asyncio.Event(), asyncio.Event(), itertools.count()

    async def state(_: Path) -> str:
        if number := next(looks):
            looking.set()
            await may_look.wait()
        return str(number)

    monkeypatch.setattr(machine, "git_state", state)
    channel = await world.open()
    await looking.wait()
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopping"))
    may_look.set()
    await until(lambda: mentions(world, channel))
    assert not world.slack.card("ship", channel)


async def test_looking_at_a_repository_runs_none_of_its_programs(world: World, repo: Path) -> None:
    hook = world.root / "hook"
    hook.write_text(f"#!/bin/sh\ntouch {world.root}/ran\n")
    hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(hook))
    channel, _ = await work(world, lambda: (repo / "a.py").write_text("new\n"))
    await world.slack.command(channel, "diff")
    await until(lambda: world.slack.of("upload"))
    assert not (world.root / "ran").exists()


async def test_diff_shows_the_last_commit_when_all_is_committed(world: World, repo: Path) -> None:
    def change() -> None:
        (repo / "a.py").write_text("new\n")
        git(repo, "commit", "-qam", "two")

    channel, mention = await work(world, change)
    await world.slack.click(channel, "show_diff", mention["blocks"][-1]["elements"][0]["value"])
    [sent] = await until(lambda: world.slack.of("upload"))
    assert "+new" in sent["content"] and "two" in sent["content"]
