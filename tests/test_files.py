"""`get`: files and folders of this computer, without a Claude turn."""

import asyncio
import os
from pathlib import Path
from typing import BinaryIO

import pytest
from conftest import OWNER, World, until
from slack_sdk.web.async_client import AsyncWebClient
from test_control import call

from saccadi import chat, config, files, terminal


def sent(world: World) -> list[str]:
    return [d["filename"] for d in world.slack.of("files.getUploadURLExternal")]


def write(path: Path, age: int = 0) -> Path:
    """A file that holds its own name and was changed that many seconds after the epoch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(path.name, errors="replace")
    os.utime(path, (age, age))
    return path


@pytest.fixture
def secrets(world: World, monkeypatch: pytest.MonkeyPatch) -> Path:
    file = write(world.root / "settings/private/secrets.env")
    monkeypatch.setattr(config, "SECRETS", file)
    return file


@pytest.mark.parametrize(
    "typed",
    ["out/a b.png", "“out/a b.png”", "'out/a b.png'", "~/out/a b.png", "{root}/out/a b.png"],
)
async def test_get_sends_a_file_without_a_claude_turn(
    world: World, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    monkeypatch.setenv("HOME", str(world.root))
    write(world.root / "out/a b.png")
    await world.slack.say(world.main, f"!get {typed.format(root=world.root)}")
    await until(lambda: world.slack.said("1/1 files", world.main))
    assert sent(world) == ["a b.png"] and world.slack.of("upload")[0]["content"] == "a b.png"
    assert world.slack.of("files.completeUploadExternal")[0]["channel_id"] == world.main
    audited = world.store._db.execute("select detail from audit where action = 'get'").fetchall()
    assert audited == [(str(world.root / "out/a b.png"),)] and not world.prompts


@pytest.mark.parametrize("name", ["Ann’s — report.txt", "Ann's -- report.txt", "square[1].txt"])
async def test_get_finds_names_with_special_characters(world: World, name: str) -> None:
    write(world.root / name)
    typed = name.replace("'", "’").replace("--", "—")
    await world.slack.command(world.main, f"get “{typed}”")
    await until(lambda: world.slack.said("1/1 files"))
    assert sent(world) == [name]


async def test_get_is_relative_to_the_folder_of_the_session(world: World) -> None:
    channel = await world.open()
    write(world.root / "alpha/report.txt")
    await world.slack.command(channel, "get report.txt")
    await until(lambda: world.slack.said("1/1 files"))
    assert world.slack.of("files.completeUploadExternal")[0]["channel_id"] == channel


async def test_get_sends_the_ten_newest_matches_and_says_there_are_more(world: World) -> None:
    for number in range(12):
        write(world.root / f"out/{number}.png", age=number)
    write(world.root / "out/not.txt")
    (world.root / "out/folder.png").mkdir()
    await world.slack.say(world.main, "!get out/*.png")
    await until(lambda: world.slack.said("12 files matched", world.main))
    assert sent(world) == [f"{number}.png" for number in range(11, 1, -1)]


async def test_get_lists_a_folder_newest_first(world: World) -> None:
    for number in range(35):
        write(world.root / f"out/{number}<.txt", age=number)
    (world.root / "out/alt").mkdir()
    (world.root / "out/broken").symlink_to("nope")
    await world.slack.say(world.main, "!get out")
    await until(lambda: world.slack.said("and 6 more", world.main))
    text = world.slack.of("chat.postMessage", world.main)[-1]["text"]
    assert text.index("alt/") < text.index("34&lt;.txt") < text.index("33&lt;.txt")
    assert "7 B" in text and " 5&lt;.txt" not in text and not sent(world)


async def test_get_says_when_nothing_is_there(world: World) -> None:
    for typed in ("nope.txt", "nope/*.png", "~nosuchuser/x"):
        await world.slack.say(world.main, f"!get {typed}")
        await until(lambda name=typed: world.slack.said(f"`{name}` was not found", world.main))  # type: ignore[misc]


async def test_an_upload_does_not_hold_up_other_messages_and_its_failure_is_told(
    world: World,
) -> None:
    write(world.root / "a.txt", age=2)
    write(world.root / "b.txt", age=1).write_text("")
    world.slack.may_upload.clear()
    world.slack.fail["files.completeUploadExternal"] = "internal_error"
    await world.slack.say(world.main, "!get *.txt")
    await until(lambda: sent(world))
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("answer: hello", world.main))
    world.slack.may_upload.set()
    await until(lambda: world.slack.said("0/2 files", world.main))
    assert world.slack.said("a.txt could not be sent", world.main)
    assert world.slack.said("b.txt could not be sent", world.main)
    assert not world.store._db.execute("select 1 from audit where action = 'get'").fetchall()


@pytest.mark.parametrize(
    "typed",
    [
        "settings/private/secrets.env",
        "settings/private",
        "settings/private/nope",
        "alpha/../settings/private/secrets.env",
        "“settings/private/secrets.env”",
        "link.env",
        "links/private",
        "links/private/secrets.env",
    ],
)
async def test_the_slack_tokens_are_never_sent_or_listed(
    world: World, secrets: Path, typed: str
) -> None:
    (world.root / "link.env").symlink_to(secrets)
    (world.root / "links").mkdir()
    (world.root / "links/private").symlink_to(secrets.parent)
    await world.slack.say(world.main, f"!get {typed}")
    await until(lambda: world.slack.said("The Slack tokens", world.main))
    assert not sent(world) and not world.slack.said("secrets.env")


async def test_globs_and_listings_leave_the_slack_tokens_out(world: World, secrets: Path) -> None:
    write(world.root / "settings/other/open.env")
    (world.root / "settings/other/link.env").symlink_to(secrets)
    await world.slack.say(world.main, "!get settings/*/*.env")
    await until(lambda: world.slack.said("1/1 files", world.main))
    await world.slack.say(world.main, "!get settings/private/*")
    await until(lambda: world.slack.said("The Slack tokens", world.main))
    await world.slack.say(world.main, "!get settings/other")
    await until(lambda: world.slack.said("open.env", world.main))
    await world.slack.say(world.main, "!get settings")
    await until(lambda: world.slack.said("other/", world.main))
    assert sent(world) == ["open.env"]
    assert not world.slack.said("link.env") and not world.slack.said("private/\\n")
    assert not world.slack.said("secrets.env")


async def test_claude_cannot_send_the_slack_tokens(world: World, secrets: Path) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    (world.root / "alpha/link.env").symlink_to(secrets)
    for path in (str(secrets), "link.env", "../settings/private/secrets.env"):
        assert (await call(world, "project", "send_file", {"path": path})).is_error
    assert not sent(world)


@pytest.mark.parametrize("swap", ["link", "pipe", "folder", "grown"])
async def test_a_file_swapped_during_an_earlier_upload_is_not_sent(
    world: World, secrets: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    monkeypatch.setattr(chat, "FILE_LIMIT", 20)
    write(world.root / "out/a.png", age=2)
    target = write(world.root / "out/b.png", age=1)
    world.slack.may_upload.clear()
    await world.slack.say(world.main, "!get out/*.png")
    await until(lambda: sent(world))
    target.unlink()
    if swap == "link":
        target.symlink_to(secrets)
    elif swap == "pipe":
        os.mkfifo(target)
    elif swap == "folder":
        target.mkdir()
    else:
        target.write_text("x" * 21)
    world.slack.may_upload.set()
    await until(lambda: world.slack.said("1/2 files", world.main))
    assert [d["content"] for d in world.slack.of("upload")] == ["a.png"]
    assert world.slack.said("b.png could not be sent", world.main)


async def test_every_sender_checks_the_file_it_opened(world: World, secrets: Path) -> None:
    (world.root / "link").symlink_to(secrets)
    client = AsyncWebClient(token="xoxb-test", base_url=f"{world.slack.url}/api/")
    sender = chat.Chat(client, OWNER)
    with pytest.raises(chat.FileError, match="The Slack tokens"):
        await sender.send_file(world.main, world.root / "link", "")
    empty = world.root / "bos.txt"
    empty.touch()
    with pytest.raises(chat.FileError, match=str(empty)):
        await sender.send_file(world.main, empty, "")
    assert not sent(world)


@pytest.mark.parametrize("matching", ["*.png", "*"])
async def test_a_glob_stops_at_a_limit_and_says_so(
    world: World, monkeypatch: pytest.MonkeyPatch, matching: str
) -> None:
    monkeypatch.setattr(files, "MATCHES", 3)
    for number in range(4):
        path = world.root / f"out/{number}.png"
        write(path) if matching == "*.png" else path.mkdir(parents=True)
    await world.slack.say(world.main, f"!get out/{matching}")
    await until(lambda: world.slack.said("looked at the first 3 matches", world.main))
    assert len(sent(world)) == (3 if matching == "*.png" else 0)


async def test_a_glob_that_goes_back_up_is_refused(world: World) -> None:
    write(world.root / "a.txt")
    await world.slack.say(world.main, "!get */../*.txt")
    await until(lambda: world.slack.said("cannot follow a wildcard", world.main))
    await world.slack.say(world.main, "!get alpha/../*.txt")
    await until(lambda: world.slack.said("1/1 files", world.main))


async def test_a_file_name_that_is_not_utf8_is_sent_and_listed(world: World) -> None:
    write(world.root / "out" / os.fsdecode(b"\xff.txt"), age=2)
    write(world.root / "out/b.txt", age=1)
    await world.slack.say(world.main, "!get out/*.txt")
    await until(lambda: world.slack.said("2/2 files", world.main))
    assert sent(world) == ["\ufffd.txt", "b.txt"]
    await world.slack.say(world.main, "!get out")
    await until(lambda: world.slack.said("\ufffd.txt", world.main))
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    (world.root / "alpha/link").symlink_to(world.root / "out" / os.fsdecode(b"\xff.txt"))
    assert not (await call(world, "project", "send_file", {"path": "link"})).is_error


async def test_a_file_that_matches_through_a_link_too_is_sent_once(world: World) -> None:
    write(world.root / "a.txt", age=1)
    write(world.root / "c.txt", age=2)
    (world.root / "b.txt").symlink_to("a.txt")
    await world.slack.say(world.main, "!get *.txt")
    await until(lambda: world.slack.said("2/2 files", world.main))
    assert sent(world) == ["c.txt", "a.txt"]


async def test_only_two_gets_run_at_a_time(world: World) -> None:
    for name in ("a", "b", "c"):
        write(world.root / f"{name}.txt")
    world.slack.may_upload.clear()
    for name in ("a", "b", "c"):
        await world.slack.say(world.main, f"!get {name}.txt")
    await until(lambda: len(sent(world)) >= 2)
    await asyncio.sleep(0.1)
    assert len(sent(world)) == 2
    world.slack.may_upload.set()
    await until(lambda: len(world.slack.of("upload")) == 3)


async def test_a_token_file_that_links_out_of_its_folder_is_protected(
    world: World, secrets: Path
) -> None:
    real = write(world.root / "dots/real.env")
    secrets.unlink()
    secrets.symlink_to(real)
    for typed in ("dots/real.env", "dots/*"):
        await world.slack.say(world.main, f"!get {typed}")
    await until(lambda: world.slack.said("The Slack tokens", world.main))
    await until(lambda: world.slack.said("was not found", world.main))
    with pytest.raises(chat.FileError, match="The Slack tokens"):
        chat._open(real)
    assert not sent(world)


async def test_a_refused_name_that_is_not_utf8_reaches_claude(world: World) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    (world.root / "alpha/link").symlink_to(os.fsdecode(b"\xff"))
    result = await call(world, "project", "send_file", {"path": "link"})
    assert result.is_error and "\ufffd is not a file" in result.content[0].text


async def test_memory_does_not_show_the_slack_tokens(world: World, secrets: Path) -> None:
    copy = write(secrets.parent / "backup.md")  # only links to .md files are listed at all
    copy.write_text("SLACK_BOT_TOKEN=invented")
    home = terminal.HOME / ".claude"
    home.mkdir(parents=True)
    (home / "CLAUDE.md").symlink_to(copy)
    await world.slack.say(world.main, "!memory 1")
    await until(lambda: world.slack.said("The Slack tokens", world.main))
    assert not world.slack.of("upload")


async def test_a_large_file_is_announced_and_arrives_whole(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat, "LARGE", 500_000)
    monkeypatch.setattr(chat, "PIECE", 1000)
    text = "".join(f"{n:09}\n" for n in range(80_000))
    (world.root / "big.txt").write_text(text)
    world.slack.may_upload.clear()
    await world.slack.say(world.main, f"!get {world.root}/big.txt")
    await until(lambda: world.slack.said("Sending big.txt (781 KB)", world.main))
    assert not world.slack.said("1/1 files", world.main)
    world.slack.may_upload.set()
    await until(lambda: world.slack.said("1/1 files", world.main))
    assert [d["content"] for d in world.slack.of("upload")] == [text]


async def test_a_file_that_shrinks_on_the_way_is_not_sent_as_whole(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = world.root / "log.txt"
    path.write_text("x" * 5000)
    opened = chat._open

    def cut(name: Path) -> tuple[BinaryIO, int]:
        found = opened(name)
        path.write_text("x")
        return found

    monkeypatch.setattr(chat, "_open", cut)
    await world.slack.say(world.main, f"!get {path}")
    await until(
        lambda: world.slack.said(
            "log.txt could not be sent: the file became shorter while it was sent", world.main
        )
    )
    assert not world.slack.of("files.completeUploadExternal")


async def test_a_file_that_grows_on_the_way_is_sent_as_it_was(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = world.root / "log.txt"
    path.write_text("first")
    opened = chat._open

    def grow(name: Path) -> tuple[BinaryIO, int]:
        found = opened(name)
        path.write_text("first and more")
        return found

    monkeypatch.setattr(chat, "_open", grow)
    await world.slack.say(world.main, f"!get {path}")
    await until(lambda: world.slack.said("1/1 files", world.main))
    assert [d["content"] for d in world.slack.of("upload")] == ["first"]


@pytest.mark.parametrize("answer", ["garbage", "redirect"])
async def test_a_refused_upload_is_told_without_its_address(
    world: World, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    world.slack.upload_answer = answer
    await world.slack.say(world.main, f"!get {write(world.root / 'a.txt')}")
    await until(
        lambda: world.slack.said("a.txt could not be sent: Slack did not take the file", world.main)
    )
    assert "/upload" not in str(world.slack.of("chat.postMessage")) + caplog.text
    assert not world.slack.of("files.completeUploadExternal")
