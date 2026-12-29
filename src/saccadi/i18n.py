"""The language of what the bridge says in Slack: English in the code, others by a catalogue."""

from datetime import datetime
from typing import Any

from saccadi import tr

CATALOGUES: dict[str, dict[str, str]] = {"en": {}, "tr": tr.WORDS}
_chosen: list[dict[str, str]] = [CATALOGUES["en"]]


def use(language: str) -> None:
    _chosen[0] = CATALOGUES[language]


def t(text: str, **fields: Any) -> str:
    """The text in the chosen language, with its fields filled in."""
    found = _chosen[0].get(text, text)
    return found.format(**fields) if fields else found


def every(text: str) -> list[str]:
    """The text in all languages, to find what was posted before a change of the language."""
    return [words.get(text, text) for words in CATALOGUES.values()]


def clock(at: datetime) -> str:
    return at.strftime(t("%b %d, %H:%M"))
