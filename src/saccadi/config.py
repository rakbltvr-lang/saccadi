"""Settings from the owner's private secrets file."""

import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

from saccadi.i18n import CATALOGUES

SECRETS = Path.home() / ".config/saccadi/secrets.env"
STATE_DIR = Path.home() / ".local/state/saccadi"
PREFIXES = {
    "SLACK_BOT_TOKEN": ("xoxb-",),
    "SLACK_APP_TOKEN": ("xapp-",),
    "SLACK_OWNER_USER_ID": ("U", "W"),
}
CHOICES = {  # the first one is the default
    "LANGUAGE": tuple(CATALOGUES),
    "PERMISSIONS": ("ask", "bypass"),
    "SHELL_COMMAND": ("off", "on"),
}
NEEDED = {
    "claude": "install Claude Code and sign in, see https://code.claude.com/docs/en/setup",
    "git": "install the package git",
    # Without the sandbox a command of Claude's could read the Slack tokens.
    "bwrap": "install the package bubblewrap",
    "socat": "install the package socat",
}


class ConfigError(Exception):
    """A setting the owner has to fix; the message says how."""


@dataclass(frozen=True)
class Config:
    bot_token: str = field(repr=False)
    app_token: str = field(repr=False)
    owner: str
    projects_root: Path
    language: str = "en"
    bypass: bool = False  # sessions work without asking for permission
    shell_command: bool = False  # the owner may run commands with `sh`
    api_key: str = field(default="", repr=False)  # empty: Claude Code uses its own login


def values(path: Path) -> dict[str, str]:
    """Read the file directly: tokens in the environment would leak into every session."""
    if not path.is_file():
        raise ConfigError(f"{path} is missing; run: saccadi setup")
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"{path} is readable by others; run: chmod 600 {path}")
    found: dict[str, str] = {}
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.lstrip().startswith("#"):
            found[key.strip()] = value.strip().strip("\"'")
    return found


def user_token() -> str:
    """The owner's own token, for their to-dos; read at each use, so adding it needs no restart."""
    token = values(SECRETS).get("SLACK_USER_TOKEN", "")
    if not token.startswith("xoxp-"):
        raise ConfigError("The owner's To-dos are not connected yet; see README.md, 'To-dos'")
    return token


def load(path: Path = SECRETS) -> Config:
    return parse(values(path), path)


def parse(values: dict[str, str], path: Path) -> Config:
    """The settings, or a ConfigError that names the first wrong one."""
    if values.get("SLACK_APP_TOKEN", "").startswith("xoxe."):
        # Accepting it would look fine and then stop answering.
        raise ConfigError(
            "SLACK_APP_TOKEN is a rotating token that expires after 12 hours; "
            "create the app without token rotation, see README.md, 'The Slack app'"
        )
    for key, prefixes in PREFIXES.items():
        if not values.get(key, "").startswith(prefixes):
            raise ConfigError(f"{key} in {path} must start with {' or '.join(prefixes)}")
    chosen = {}
    for key, choices in CHOICES.items():
        chosen[key] = values.get(key) or choices[0]
        if chosen[key] not in choices:
            raise ConfigError(f"{key} in {path} must be {' or '.join(choices)}")
    if not values.get("PROJECTS_ROOT"):
        raise ConfigError(
            f"PROJECTS_ROOT is missing in {path}: the folder that holds your projects"
        )
    root = Path(values["PROJECTS_ROOT"]).expanduser().resolve()
    if not root.is_dir():
        raise ConfigError(f"PROJECTS_ROOT {root} is not a directory")
    return Config(
        bot_token=values["SLACK_BOT_TOKEN"],
        app_token=values["SLACK_APP_TOKEN"],
        owner=values["SLACK_OWNER_USER_ID"],
        projects_root=root,
        language=chosen["LANGUAGE"],
        bypass=chosen["PERMISSIONS"] == "bypass",
        shell_command=chosen["SHELL_COMMAND"] == "on",
        api_key=values.get("ANTHROPIC_API_KEY", ""),
    )


def check_programs() -> None:
    for name, how in NEEDED.items():
        if shutil.which(name) is None:
            raise ConfigError(f"the program {name} was not found: {how}")
