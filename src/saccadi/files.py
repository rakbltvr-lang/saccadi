"""Finds and lists files of this computer for the owner; the Slack tokens stay out of reach."""

import contextlib
import glob
import os
import re
import stat
from collections.abc import Iterable
from datetime import datetime
from itertools import islice
from pathlib import Path

from saccadi import config
from saccadi.i18n import t

ENTRIES = 30  # of a folder: what a phone shows without much scrolling
MATCHES = 10_000  # of a glob, looked at
BACK_UP = re.compile(r"[*?[].*/\.\.(/|$)")  # multiplies the matches without new files


class SecretError(Exception):
    """The path leads into the folder of the Slack tokens."""


class PatternError(Exception):
    """A glob that goes back up after a wildcard."""


def shown(path: Path) -> str:
    """As text that can be sent and stored: a name may hold bytes that are not UTF-8."""
    return os.fsencode(path).decode(errors="replace")


def is_secret(path: Path) -> bool:
    """Also through a link or `..`, and when the token file itself links out of its folder."""
    real = path.resolve()
    return real.is_relative_to(config.SECRETS.parent.resolve()) or real == config.SECRETS.resolve()


def _newest(paths: Iterable[Path]) -> list[tuple[Path, os.stat_result]]:
    found = []
    for path in paths:
        with contextlib.suppress(OSError):  # deleted just now, or a broken link
            if not is_secret(path):
                found.append((path, path.stat()))
    return sorted(found, key=lambda entry: entry[1].st_mtime, reverse=True)


def find(cwd: Path, names: Iterable[str]) -> tuple[list[Path], bool]:
    """The file, folder or files of a glob that the first fitting name stands for.

    The flag tells that a glob had more matches than are looked at.
    """
    cut = False
    for name in map(os.path.expanduser, dict.fromkeys(names)):
        path = cwd / name
        if is_secret(path):
            raise SecretError
        if path.exists():  # before the glob: a real name may hold [ or *
            return [path.resolve()], False
        if BACK_UP.search(name):
            raise PatternError
        matches = list(islice(glob.iglob(name, root_dir=cwd), MATCHES + 1))
        cut = cut or len(matches) > MATCHES
        newest = _newest(cwd / match for match in matches[:MATCHES])
        files = [match.resolve() for match, about in newest if stat.S_ISREG(about.st_mode)]
        if files:
            return list(dict.fromkeys(files)), cut  # one file may match through a link too
    return [], cut


def size(count: float) -> str:
    for unit in ("B", "KB", "MB"):
        if count < 1024:
            return f"{count:.0f} {unit}"
        count /= 1024
    return f"{count:.1f} GB"


def listing(folder: Path) -> str:
    entries = _newest(folder.iterdir())
    lines = [shown(folder)]
    for path, about in entries[:ENTRIES]:
        is_folder = stat.S_ISDIR(about.st_mode)
        at = datetime.fromtimestamp(about.st_mtime).strftime(t("%Y-%m-%d %H:%M"))
        lines.append(
            f"{at} {shown(Path(path.name))}" + ("/" if is_folder else f" · {size(about.st_size)}")
        )
    if not entries:
        lines.append(t("(empty)"))
    if len(entries) > ENTRIES:
        lines.append(t("… and {count} more", count=len(entries) - ENTRIES))
    return "\n".join(lines)
