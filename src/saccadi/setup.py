"""First steps in a terminal: the settings file, the service, and what is still missing."""

import asyncio
import json
import os
import shutil
import signal
import sys
from getpass import getpass
from importlib.resources import files
from pathlib import Path
from urllib.parse import quote

from aiohttp import ClientError
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from saccadi import config, login, machine

UNIT = "saccadi.service"
UNITS = Path.home() / ".config/systemd/user"
SANDBOX = ("bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net")
STEPS = """\
1. Open this link, choose your workspace, then Create and Install to Workspace:

{link}

2. OAuth & Permissions: copy the Bot User OAuth Token (xoxb-...).
3. Basic Information, App-Level Tokens: generate one with the scope connections:write (xapp-...).
4. In Slack: your profile, the three dots, Copy member ID (U...).
"""
QUESTIONS = {  # the tokens are not shown while they are typed
    "SLACK_BOT_TOKEN": "Bot token",
    "SLACK_APP_TOKEN": "App-level token",
    "SLACK_OWNER_USER_ID": "Your member ID, the only person it will obey",
    "PROJECTS_ROOT": "The folder that holds your projects",
}


def _packaged(name: str) -> str:
    return files("saccadi").joinpath(name).read_text()


def manifest_link() -> str:
    """Slack's own link for a new app with the settings filled in."""
    compact = json.dumps(json.loads(_packaged("slack-manifest.json")), separators=(",", ":"))
    return f"https://api.slack.com/apps?new_app=1&manifest_json={quote(compact)}"


async def check_slack(client: AsyncWebClient, settings: config.Config) -> set[str]:
    """Refuse wrong tokens or a wrong owner; the result is the permissions the app still lacks."""
    checks = (
        ("SLACK_BOT_TOKEN", client.auth_test()),
        ("SLACK_APP_TOKEN", client.apps_connections_open(app_token=settings.app_token)),
        ("SLACK_OWNER_USER_ID", client.users_info(user=settings.owner)),
    )
    answers = await asyncio.gather(*(check for _, check in checks), return_exceptions=True)
    for (key, _), answer in zip(checks, answers, strict=True):
        if isinstance(answer, SlackApiError):
            raise config.ConfigError(
                f"Slack refused {key} in {config.SECRETS}: {answer.response['error']}; "
                "see README.md, 'The Slack app'"
            ) from answer
        if isinstance(answer, BaseException):
            raise answer
    [about, *_] = answers
    headers = getattr(about, "headers", {})
    granted = next((v for k, v in headers.items() if k.lower() == "x-oauth-scopes"), "")
    wanted = json.loads(_packaged("slack-manifest.json"))["oauth_config"]["scopes"]["bot"]
    return set(wanted) - set(granted.split(",")) if granted else set()


async def check(client: AsyncWebClient | None = None) -> bool:
    """Say line by line what works; False when something keeps it from working."""
    fine = True

    def tell(good: bool, what: str, how: str = "") -> None:
        nonlocal fine
        fine = fine and good
        print(f"✓ {what}" if good else f"✗ {what}: {how}")

    for name, how in config.NEEDED.items():
        tell(shutil.which(name) is not None, name, how)
    if shutil.which("bwrap"):
        code, _ = await machine.run(*SANDBOX, "true")
        how = "bwrap cannot start; see https://code.claude.com/docs/en/sandboxing"
        tell(code == 0, "sandbox", how)
    try:
        settings = config.load(config.SECRETS)
        tell(True, "settings file")
    except config.ConfigError as error:
        tell(False, "settings file", str(error))
        return False
    try:
        lacking = await check_slack(client or AsyncWebClient(token=settings.bot_token), settings)
        how = f"the app lacks {', '.join(sorted(lacking))}; update its manifest and reinstall it"
        tell(not lacking, "Slack", how)
    except config.ConfigError as error:
        tell(False, "Slack", str(error))
    except (ClientError, OSError) as error:
        tell(False, "Slack", f"not reached ({type(error).__name__}); is the computer online?")
    if settings.api_key:
        tell(True, "Claude: the API key of the settings file is used (not tested)")
    else:
        tell((await login.status()).logged_in is True, "Claude login", "run: claude auth login")
    if shutil.which("gh") is None:
        print("– gh is not installed, so Claude cannot open pull requests")
    if settings.bypass:
        print("– PERMISSIONS=bypass: Claude runs commands and edits files without asking")
    _, state = await machine.run("systemctl", "--user", "is-active", UNIT)
    print(f"– service: {state.strip() or 'no systemd'}")
    return fine


def _ask(key: str, present: str) -> str:
    hidden = key.endswith("_TOKEN")
    kept = f" [{'keep the present one' if hidden else present}]" if present else ""
    typed = (getpass if hidden else input)(f"{QUESTIONS[key]}{kept}: ").strip()
    return typed or present


def _save(values: dict[str, str]) -> None:
    """Replace only the asked settings; others cannot read the file at any moment."""
    path = config.SECRETS.resolve()  # also when it is a link
    lines = path.read_text().splitlines() if path.is_file() else []
    kept = [line for line in lines if line.partition("=")[0].strip() not in values]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    draft = path.with_name(f"{path.name}.new")
    draft.unlink(missing_ok=True)
    with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write("\n".join([*kept, *(f"{key}={value}" for key, value in values.items()), ""]))
    draft.replace(path)


def _escaped(path: str) -> str:
    """For a quoted value of a unit file, where % and a quote have a meaning."""
    return path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def unit() -> str:
    """The packaged unit, which also finds programs that are installed in unusual folders."""
    text = _packaged(UNIT)
    own = shutil.which("saccadi") or os.path.abspath(sys.argv[0])
    usual = {str(Path.home() / ".local/bin"), "/usr/local/bin", "/usr/bin", "/bin"}
    found = [os.path.dirname(shutil.which(name) or "") for name in (*config.NEEDED, "gh")]
    extra = [f for f in dict.fromkeys(found) if f and f not in usual]
    folders = "".join(f"{_escaped(folder)}:" for folder in extra)
    return text.replace("PATH=", f"PATH={folders}").replace("%h/.local/bin/saccadi", _escaped(own))


async def _install() -> None:
    UNITS.mkdir(parents=True, exist_ok=True)
    (UNITS / UNIT).write_text(unit())
    for command in (["daemon-reload"], ["enable", UNIT], ["restart", UNIT]):
        code, _ = await machine.run("systemctl", "--user", *command)
        if code:
            raise config.ConfigError(f"systemctl --user {' '.join(command)} failed")
    print("The service runs and starts with your next login. #cc-main appears in Slack.")
    print(f"Its log: journalctl --user -u {UNIT} -f")
    print("To start it before you log in: loginctl enable-linger")


async def setup(client: AsyncWebClient | None = None) -> bool:
    """Ask for the settings until Slack accepts them, then offer the service."""
    if not sys.stdin.isatty():
        raise config.ConfigError("setup asks questions: run it in a terminal")
    # asyncio would only note a Ctrl+C, and the question would wait on.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    config.check_programs()
    values = config.values(config.SECRETS) if config.SECRETS.is_file() else {}
    if not all(values.get(key) for key in QUESTIONS):
        print(STEPS.format(link=manifest_link()))
    while True:
        for key in QUESTIONS:
            values[key] = _ask(key, values.get(key, ""))
        try:
            settings = config.parse(values, config.SECRETS)
            await check_slack(client or AsyncWebClient(token=settings.bot_token), settings)
            break
        except config.ConfigError as error:
            if not any(key in str(error) for key in QUESTIONS):
                raise  # another line of the file, which no answer here can mend
            print(f"\n✗ {error}\nPress Enter to keep an answer.\n")
        except (ClientError, OSError) as error:
            print(
                f"\n✗ Slack was not reached ({type(error).__name__}). Press Enter to try again.\n"
            )
    values["PROJECTS_ROOT"] = str(settings.projects_root)  # the service starts in another folder
    _save({key: values[key] for key in QUESTIONS})
    print(f"\nSaved in {config.SECRETS}, which only you can read.\n")
    fine = await check(client)
    if not fine:
        print("\nFix what is marked with ✗, then run: saccadi setup")
        return False
    code, _ = await machine.run("systemctl", "--user", "show-environment")
    if code:
        print("\nThere is no systemd for a service here. Start it with: saccadi")
        return True
    wanted = input("\nRun it as a service in the background? [Y/n] ")  # noqa: ASYNC250  (nothing else runs)
    if wanted.strip().lower() in ("", "y", "yes"):
        await _install()
    else:
        print("Start it with: saccadi")
    return True
