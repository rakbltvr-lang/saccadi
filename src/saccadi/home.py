"""The bot's Home tab, a control panel, and the form that opens a session."""

from pathlib import Path
from typing import Any

from saccadi import cards, machine, terminal
from saccadi.bridge import Bridge
from saccadi.i18n import t
from saccadi.quote import SHOWN, Quote

LISTED = 20  # a Home tab holds 100 blocks
TERMINALS = 5
OPTIONS = 100  # Slack's limit for one menu
MODELS = ("opus", "fable", "sonnet", "haiku")


def _header(text: str) -> cards.Block:
    return {"type": "header", "text": {"type": "plain_text", "text": text}}


async def view(bridge: Bridge) -> dict[str, Any]:
    blocks: list[cards.Block] = [
        {
            "type": "actions",
            "elements": [
                cards.button(t("➕ New session"), "new_form", "new", "primary"),
                cards.button(t("🔄 Refresh"), "refresh", "refresh"),
            ],
        },
        _header(t("Sessions")),
    ]
    for channel, session in list(bridge.sessions.items())[:LISTED]:
        row = session.row
        facts = " · ".join(x for x in (row.cwd.name, row.model, row.effort, row.mode) if x)
        blocks.append(cards.section(f"<#{channel}> {session.state}\n{cards.escape(facts)}"))
        buttons = [cards.button(t("⏹️ Stop"), "stop_session", channel)]
        if row.kind != "main":
            close = cards.button(t("Close"), "close_session", channel, "danger")
            close["confirm"] = {
                "title": {"type": "plain_text", "text": t("Close the session?")},
                "text": {
                    "type": "plain_text",
                    "text": t("The channel is archived and running work stops."),
                },
                "confirm": {"type": "plain_text", "text": t("Close")},
                "deny": {"type": "plain_text", "text": t("Cancel")},
            }
            buttons.append(close)
        blocks.append({"type": "actions", "elements": buttons})
    ours = {s.row.session_id for s in bridge.sessions.values() if s.row.session_id}
    blocks.append(_header(t("Other sessions on this computer")))
    for info in (await terminal.recent(None, ours))[:TERMINALS]:
        text = f"*{cards.escape(info.summary[:100])}*\n{cards.escape(Path(info.cwd or '').name)}"
        blocks.append(
            cards.section(text)
            | {"accessory": cards.button(t("Go on in Slack"), "take_over", info.session_id)}
        )
    blocks += [
        _header(t("Planned work")),
        cards.section(bridge.schedules()[: cards.DETAIL_LIMIT] or t("Nothing is planned.")),
        _header(t("Computer")),
        cards.section((await machine.read()).text()),
    ]
    return {"type": "home", "blocks": cards.redact(blocks)}


def _option(value: str, label: str) -> dict[str, Any]:
    return {"text": {"type": "plain_text", "text": label[: cards.LABEL_LIMIT]}, "value": value}


def _field(name: str, label: str, element: dict[str, Any], optional: bool = False) -> cards.Block:
    return {
        "type": "input",
        "block_id": name,
        "optional": optional,
        "label": {"type": "plain_text", "text": label},
        "element": {"action_id": name, **element},
    }


def _menu(labels: dict[str, str]) -> dict[str, Any]:
    """A menu of values with their labels."""
    options = [_option(value, label) for value, label in list(labels.items())[:OPTIONS]]
    return {"type": "static_select", "options": options, "show_search_input": True}


def form(projects: list[str]) -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": "new_session",
        "title": {"type": "plain_text", "text": t("New session")},
        "submit": {"type": "plain_text", "text": t("Start")},
        "close": {"type": "plain_text", "text": t("Cancel")},
        "blocks": [
            _field("project", t("Project"), _menu({name: name for name in projects})),
            _field("task", t("Task"), {"type": "plain_text_input", "multiline": True}),
            _field("model", "Model", _menu({name: name for name in MODELS}), optional=True),
        ],
    }


def quote_form(bridge: Bridge, quote: Quote, number: str) -> dict[str, Any]:
    """Asks which session gets a quoted message; the form carries only the message's number."""

    def plain(text: str) -> cards.Block:
        return {"type": "section", "text": {"type": "plain_text", "text": text}}

    view: dict[str, Any] = {
        "type": "modal",
        "callback_id": "send_to_claude",
        "private_metadata": number,
        "title": {"type": "plain_text", "text": t("Send to Claude")},
        "close": {"type": "plain_text", "text": t("Cancel")},
    }
    if not quote.text and not quote.files:
        return view | {"blocks": [plain(t("This message has no text or file that I can send."))]}
    start = cards.redact(quote.start)
    blocks = [plain(start if len(start) <= SHOWN else f"{start[:SHOWN]}…")]
    if len(quote.text) > SHOWN:
        blocks.append(
            plain(
                t(
                    "⚠️ Only the start is shown here, the whole has {count} characters. "
                    "When you send it, I also put all of it in the session's channel as a "
                    "file.",
                    count=len(quote.text),
                )
            )
        )
    if quote.files:
        blocks.append(
            plain(
                t(
                    "Files attached to it: {count}. I hand over those I can read.",
                    count=len(quote.files),
                )
            )
        )
    # The main session first, then the newest: a menu holds only so many.
    newest = reversed(bridge.sessions.items())
    rows = sorted(newest, key=lambda item: item[1].row.kind != "main")
    sessions = _menu({channel: f"{s.row.name} · {s.state}" for channel, s in rows})
    note = {"type": "plain_text_input", "multiline": True}
    blocks += [
        _field("session", t("Session"), sessions | {"initial_option": sessions["options"][0]}),
        _field("note", t("Your note: what should Claude do with it?"), note, optional=True),
    ]
    return view | {"submit": {"type": "plain_text", "text": t("Send")}, "blocks": blocks}


def read_form(values: dict[str, Any]) -> tuple[str, str, str | None]:
    """Project, task and model from a submitted form."""

    def picked(name: str) -> str | None:
        option = values[name][name].get("selected_option")
        return str(option["value"]) if option else None

    return picked("project") or "", str(values["task"]["task"]["value"] or ""), picked("model")
