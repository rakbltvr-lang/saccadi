"""The first steps of a new user in a terminal, with the local Slack and a stand-in for systemd."""

import json
import os
import pty
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import ClientConnectionError
from conftest import OWNER, World
from slack_sdk.web.async_client import AsyncWebClient

from saccadi import app, config, setup

ANSWERS = {"Bot token": "xoxb-1", "App-level": "xapp-1", "Your member": OWNER, "Run it": "y"}
SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/calls"
[ "$2" = is-active ] && echo active
exit 0
"""


@pytest.fixture
def terminal(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The answers to the questions; a list in one is used up answer by answer."""
    programs = tmp_path / "bin"
    programs.mkdir()
    for name in (*config.NEEDED, "gh", "saccadi"):
        (programs / name).write_text("#!/bin/sh\n")
        (programs / name).chmod(0o755)
    (programs / "systemctl").write_text(SYSTEMCTL)
    (programs / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}:/usr/bin:/bin")
    monkeypatch.setattr(config, "SECRETS", tmp_path / "config/secrets.env")
    monkeypatch.setattr(setup, "UNITS", tmp_path / "units")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    answers = {**ANSWERS, "The folder": str(world.root)}

    def answer(question: str) -> str:
        key = next(key for key in answers if question.strip().startswith(key))
        first, _, rest = answers[key].partition("|")
        answers[key] = rest or first
        return first

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(setup, "getpass", answer)
    return answers


@pytest.fixture
def client(world: World) -> AsyncWebClient:
    return AsyncWebClient(token="xoxb-test", base_url=f"{world.slack.url}/api/")


async def test_setup_saves_private_settings_and_starts_the_service(
    terminal: dict[str, str], client: AsyncWebClient, world: World, tmp_path: Path
) -> None:
    assert await setup.setup(client)
    assert config.SECRETS.stat().st_mode & 0o777 == 0o600
    loaded = config.load(config.SECRETS)
    assert (loaded.bot_token, loaded.owner, loaded.bypass) == ("xoxb-1", OWNER, False)
    calls = (tmp_path / "bin/calls").read_text().splitlines()
    assert calls[-2:] == ["--user enable saccadi.service", "--user restart saccadi.service"]
    unit = (tmp_path / "units/saccadi.service").read_text()
    assert f"PATH={tmp_path}/bin:%h/.local/bin:" in unit  # claude lies in an unusual folder here
    assert f'ExecStart="{tmp_path}/bin/saccadi"' in unit


async def test_without_internet_the_answers_are_kept_for_another_try(
    terminal: dict[str, str],
    client: AsyncWebClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real, tries = setup.check_slack, []

    async def once_offline(*args: Any) -> set[str]:
        tries.append(args)
        if len(tries) == 1:
            raise ClientConnectionError
        return await real(*args)

    monkeypatch.setattr(setup, "check_slack", once_offline)
    terminal["Bot token"] = "xoxb-1| "
    assert await setup.setup(client)
    assert "Slack was not reached" in capsys.readouterr().out
    assert config.load(config.SECRETS).bot_token == "xoxb-1"


async def test_a_wrong_line_that_is_not_asked_for_ends_the_setup(
    terminal: dict[str, str], client: AsyncWebClient
) -> None:
    config.SECRETS.parent.mkdir()
    config.SECRETS.write_text("LANGUAGE=de\n")
    config.SECRETS.chmod(0o600)
    with pytest.raises(config.ConfigError, match="LANGUAGE"):
        await setup.setup(client)


async def test_without_systemd_no_service_is_offered(
    terminal: dict[str, str],
    client: AsyncWebClient,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "bin/systemctl").write_text("#!/bin/sh\nexit 1\n")
    assert await setup.setup(client)
    assert "Start it with: saccadi" in capsys.readouterr().out
    assert not (tmp_path / "units").exists()


def test_ctrl_c_ends_a_question() -> None:
    """In a real terminal, as asyncio treats the signal in its own way."""
    pid, terminal_side = pty.fork()
    if pid == 0:
        code = "import asyncio, signal\nfrom saccadi import config, setup\n"
        code += "config.check_programs = lambda: None\nconfig.SECRETS = config.Path('/none')\n"
        os.execv(sys.executable, [sys.executable, "-c", code + "asyncio.run(setup.setup())"])  # noqa: S606
    said = b""
    while b"Bot token:" not in said:
        said += os.read(terminal_side, 4096)
    os.write(terminal_side, b"\x03")
    ended = 0
    for _ in range(200):
        ended, _ = os.waitpid(pid, os.WNOHANG)
        if ended:
            break
        time.sleep(0.02)
    else:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    os.close(terminal_side)
    assert ended


async def test_a_relative_projects_folder_is_saved_as_an_absolute_one(
    terminal: dict[str, str], client: AsyncWebClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(world.root)
    terminal["The folder"] = "."
    assert await setup.setup(client)
    assert f"PROJECTS_ROOT={world.root}\n" in config.SECRETS.read_text()


def test_paths_cannot_change_the_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / 'a %h "b"'
    folder.mkdir()
    (folder / "saccadi").write_text("#!/bin/sh\n")
    (folder / "saccadi").chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    assert f'ExecStart="{tmp_path}/a %%h \\"b\\"/saccadi"' in setup.unit()


async def test_a_refused_answer_is_asked_again_and_nothing_is_saved_before(
    terminal: dict[str, str], client: AsyncWebClient, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal["Bot token"] = "wrong|xoxb-2"
    assert await setup.setup(client)
    assert "SLACK_BOT_TOKEN" in capsys.readouterr().out
    assert config.load(config.SECRETS).bot_token == "xoxb-2"


async def test_a_second_setup_keeps_answers_and_other_settings(
    terminal: dict[str, str], client: AsyncWebClient, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await setup.setup(client)
    with config.SECRETS.open("a") as file:
        file.write("# mine\nLANGUAGE=tr\n")
    terminal.update({key: "" for key in ("Bot token", "App-level", "Your member", "The folder")})
    capsys.readouterr()
    assert await setup.setup(client)
    assert config.load(config.SECRETS).language == "tr" and "# mine" in config.SECRETS.read_text()
    assert config.load(config.SECRETS).bot_token == "xoxb-1"
    said = capsys.readouterr().out
    assert "api.slack.com" not in said and "xoxb-1" not in said


async def test_check_names_every_problem(
    terminal: dict[str, str], client: AsyncWebClient, world: World, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    assert await setup.setup(client)
    capsys.readouterr()
    assert await setup.check(client)
    assert "✗" not in capsys.readouterr().out
    (tmp_path / "bin/socat").unlink()
    (tmp_path / "bin/bwrap").write_text("#!/bin/sh\nexit 1\n")
    (world.claude / "status.json").write_text('{"loggedIn": false}')
    world.slack.fail["users.info"] = "user_not_found"
    assert not await setup.check(client)
    said = capsys.readouterr().out
    for problem in ("✗ sandbox", "✗ Slack", "user_not_found", "claude auth login"):
        assert problem in said


async def test_missing_permissions_of_the_app_are_named(
    terminal: dict[str, str], client: AsyncWebClient, world: World
) -> None:
    settings = config.Config("xoxb-1", "xapp-1", OWNER, world.root)
    assert await setup.check_slack(client, settings) == set()
    world.slack.scopes = "chat:write,commands"
    lacking = await setup.check_slack(client, settings)
    assert "groups:write" in lacking and "chat:write" not in lacking


def test_the_link_holds_the_whole_manifest() -> None:
    link = urlparse(setup.manifest_link())
    [manifest] = parse_qs(link.query)["manifest_json"]
    assert link.netloc == "api.slack.com"
    packaged = Path(setup.__file__).with_name("slack-manifest.json")
    assert json.loads(manifest) == json.loads(packaged.read_text())


async def test_setup_without_a_terminal_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(config.ConfigError, match="terminal"):
        await setup.setup()


@pytest.mark.parametrize(
    ("arguments", "said"), [(["--version"], "0.1.0"), (["--help"], "setup"), (["x"], "invalid")]
)
def test_the_command_line(
    arguments: list[str],
    said: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["saccadi", *arguments])
    start: Callable[[], None] = app.main
    with pytest.raises(SystemExit):
        start()
    shown = capsys.readouterr()
    assert said in shown.out + shown.err
