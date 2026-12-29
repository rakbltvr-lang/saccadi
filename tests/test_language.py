"""Every text the owner sees has a Turkish one with the same fields."""

import ast
import importlib
from pathlib import Path
from string import Formatter

import pytest
from conftest import World, until

from saccadi import cards, i18n, machine, reports, tr

SOURCE = Path(i18n.__file__).parent
# By a key at run time.
CHOSEN = {*cards.MCP_STATES.values(), *machine.BATTERY_STATES.values(), *reports.KINDS.values()}


def used() -> set[str]:
    found = set(CHOSEN)
    for file in SOURCE.glob("*.py"):
        module = importlib.import_module(f"saccadi.{file.stem}")
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("t", "every"):
                text = node.args[0]
                if isinstance(text, ast.Constant):
                    found.add(str(text.value))
                elif isinstance(text, ast.Name) and hasattr(module, text.id):
                    found.add(getattr(module, text.id))
    return found


def fields(text: str) -> list[str]:
    return sorted(name for _, name, _, _ in Formatter().parse(text) if name)


def test_the_turkish_catalogue_is_complete() -> None:
    assert used() == set(tr.WORDS)


@pytest.mark.parametrize("text", [w for w in tr.WORDS if "{" in w])
def test_translations_keep_the_fields(text: str) -> None:
    assert fields(tr.WORDS[text]) == fields(text)


async def test_the_chosen_language_is_spoken(world: World) -> None:
    i18n.use("tr")
    await world.slack.say(world.main, "merhaba")
    await until(lambda: world.slack.said("✅ Bitti", world.main))
    await world.slack.command(world.main, "help")
    await until(lambda: world.slack.said("yeni oturum"))
