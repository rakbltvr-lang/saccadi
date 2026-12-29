"""Slack message building: approval cards, question forms, redaction and text clean-up."""

import html
import json
import re
from itertools import batched
from typing import Any

from claude_agent_sdk import McpServerStatus

from saccadi.i18n import t

Block = dict[str, Any]

DETAIL_LIMIT = 2900  # Slack refuses longer text in one element
REASON_LIMIT = 500
LABEL_LIMIT = 75  # Slack's limit for the label of an option or a button
ROW_LIMIT = 25  # Slack's limit for the buttons in one block
NOTICE_LIMIT = 150  # about what a phone shows of a notification
VALUE_LIMIT = 2000  # Slack's limit for what a button carries
BLOCK_LIMIT = 50  # Slack's limit for one message
OWN_SERVER = "bridge"  # the MCP server through which Claude sends files here
MCP_NAME_LIMIT = 120
MCP_ERROR_LIMIT = 200
MCP_STATES = {
    "connected": "🟢 connected",
    "failed": "🔴 not connected",
    "needs-auth": "🔑 needs a sign-in: `claude mcp login` on the computer, or `/mcp` in a "
    "terminal, then reconnect",
    "pending": "⏳ connecting",
    "disabled": "⚪ off",
}
SECRET = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2}))(?:xox[a-z]-[\w-]{10,}|xapp-[\w-]{10,}|sk-[\w-]{20,}|gh[pousr]_\w{20,}|github_pat_\w{20,}"
    r"|AKIA[0-9A-Z]{16}|AIza[\w-]{35}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,})"
    # Only key-like text after the header: a command that follows it must stay visible.
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----(?:(?:\s|\\[rn])*[A-Za-z0-9+/=]{16,})*"
    r"(?:(?:\s|\\[rn])*(?:[A-Za-z0-9+/=]+(?:\s|\\[rn])*)?-----END [A-Z ]*PRIVATE KEY-----)?"
)
LINK = re.compile(r"<((?:https?|mailto):[^|>]+)(?:\|([^>]*))?>")
URL = re.compile(r"\w+://\S+")
MASK = "[hidden]"
# Markdown marks and what stays of them; bold goes first, as it may hold the others.
MARKS = (
    (re.compile(r"^\s*(?:(?:#{1,6}|>|[-*+])\s+)*"), ""),
    (re.compile(r"!?\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"(\*\*|~~)(.+?)\1"), r"\2"),
    (re.compile(r"(`+)(.+?)\1|(?<!\w)([*_])(?=\S)(.+?)(?<=\S)\3(?!\w)"), r"\2\4"),
)


def redact(value: Any) -> Any:
    """Mask token-shaped text anywhere in a message, however deep it is nested."""
    if isinstance(value, str):
        return SECRET.sub(t(MASK), value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    return value


def _typed(link: re.Match[str]) -> str:
    url, label = link[1], link[2]
    # Slack makes links of names such as main.py and of mail addresses.
    return label if label and url in (f"http://{label}", f"mailto:{label}") else url


def from_slack(text: str) -> str:
    """What the owner typed: Slack wraps links in <> and escapes &, < and >."""
    return html.unescape(LINK.sub(_typed, text)).strip()


def escape(text: str) -> str:
    return html.escape(text, quote=False)


def brief(text: str) -> str:
    """One short line for a notification, ready to post."""
    line = " ".join(redact(text).split())  # masked first: a cut token is not recognised
    return escape(line if len(line) <= NOTICE_LIMIT else line[: NOTICE_LIMIT - 1] + "…")


def first_line(answer: str) -> str:
    """The first line with words of Claude's markdown, without its marks."""
    for line in redact(answer).splitlines():
        if line.lstrip().startswith("```"):
            continue
        plain = str(line[:DETAIL_LIMIT])
        for mark, kept in MARKS:
            plain = mark.sub(kept, plain)
        if re.search(r"\w", plain):
            return plain.strip()
    return ""


def section(text: str) -> Block:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def button(label: str, action: str, value: str, style: str | None = None) -> Block:
    block: Block = {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action,
        "value": value,
    }
    return block | ({"style": style} if style else {})


def finished(text: str, number: str) -> list[Block]:
    """The notice about work that changed files, with what can follow it."""
    buttons = [button(t("Changes"), "show_diff", number), button("Commit + PR", "ship", number)]
    return [section(text), {"type": "actions", "elements": buttons}]


def ask_first(block: Block, title: str, text: str) -> Block:
    """A button that asks before it acts."""
    plain = {"type": "plain_text"}
    return block | {
        "confirm": {
            "title": {**plain, "text": title},
            "text": {**plain, "text": text},
            "confirm": {**plain, "text": t("Yes")},
            "deny": {**plain, "text": t("Cancel")},
        }
    }


def mcp_error(text: str, server: McpServerStatus) -> str:
    """A server's error text without its address and what its settings hold."""
    config: Any = server.get("config", {})
    held = [*config.get("args", []), *config.get("env", {}).values()]
    held += config.get("headers", {}).values()
    # A header is "Bearer x", an error may name only x; short words are flags, not secrets.
    for word in sorted(" ".join(held).split(), key=len, reverse=True):
        if len(word) >= 8:  # noqa: PLR2004
            text = text.replace(word, t(MASK))
    return escape(redact(URL.sub(t(MASK), text))[:MCP_ERROR_LIMIT])


def _mcp_server(server: McpServerStatus) -> list[Block]:
    name, status = server["name"], server["status"]
    text = (
        f"*{escape(redact(name)[:MCP_NAME_LIMIT])}* · {t(MCP_STATES.get(status, escape(status)))}"
    )
    if status == "connected":
        text += t(" · {count} tools", count=len(server.get("tools", [])))
    if error := server.get("error"):
        text += f"\n{mcp_error(error, server)}"
    value = name[:VALUE_LIMIT]
    buttons = []
    if status in ("failed", "needs-auth"):
        buttons.append(button(t("Reconnect"), "mcp_reconnect", value))
    if status == "disabled":
        buttons.append(button(t("Turn on"), "mcp_on", value))
    else:
        off = t(
            "Its tools go away in this project, also in the terminal, until you turn it on again."
        )
        buttons.append(
            ask_first(button(t("Turn off"), "mcp_off", value), t("Turn the server off?"), off)
        )
    if name == OWN_SERVER:
        return [section(text)]
    if len(buttons) == 1:
        return [section(text) | {"accessory": buttons[0]}]
    return [section(text), {"type": "actions", "elements": buttons}]


def mcp(servers: list[McpServerStatus]) -> list[Block]:
    """The servers with their buttons, as many as one message takes."""
    blocks: list[Block] = []
    for shown, server in enumerate(servers):
        added = _mcp_server(server)
        if len(blocks) + len(added) >= BLOCK_LIMIT:  # one is kept for this notice
            more = t(
                "… and {count} more servers. To find one: `mcp <name>`", count=len(servers) - shown
            )
            return [*blocks, section(escape(more))]
        blocks += added
    return blocks


def _weight(item: tuple[str, Any]) -> tuple[bool, int]:
    return item[0] == "description", len(str(item[1]))


def tool_detail(tool: str, data: dict[str, Any]) -> str:
    """The full thing being approved."""
    if tool == "Bash" and set(data) <= {"command", "description", "timeout"}:
        return str(data.get("command", ""))
    if tool == "ExitPlanMode" and data.get("plan") and set(data) <= {"plan", "planFilePath"}:
        return str(data["plan"])
    return "\n".join(
        f"{key}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
        # Flags such as a sandbox bypass first, so a long text cannot push them off the card.
        for key, value in sorted(data.items(), key=_weight)
    )


def approval(
    request: str, owner: str, tool: str, detail: str, reason: str, always: str | None
) -> list[Block]:
    shown = redact(detail)
    notes = []
    if shown != detail:
        notes.append(t("⚠️ Parts that look like secrets are hidden."))
    if len(shown) > DETAIL_LIMIT:
        shown = shown[:DETAIL_LIMIT]
        notes.append(t("⚠️ Only the start is shown here; *the attached file has all of it*."))
    if always:
        notes.append(
            t("“Always allow” saves this rule in this project: `{rule}`", rule=escape(always))
        )
    if reason:
        notes.append(escape(reason[:REASON_LIMIT]))
    buttons = [button(t("Allow"), "approve_once", request, "primary")]
    if always:
        buttons.append(button(t("Always allow"), "approve_always", request))
    buttons.append(button(t("Deny"), "deny", request, "danger"))
    preformatted = {
        "type": "rich_text_preformatted",
        "elements": [{"type": "text", "text": shown or t("(empty)")}],
    }
    return [
        section(
            t("🔐 <@{owner}> Claude asks for permission: *{tool}*", owner=owner, tool=escape(tool))
        ),
        {"type": "rich_text", "elements": [preformatted]},
        *([section("\n".join(notes)[:DETAIL_LIMIT])] if notes else []),
        {"type": "actions", "elements": buttons},
    ]


def questions(request: str, owner: str, asked: list[dict[str, Any]]) -> list[Block]:
    blocks = [section(t("❓ <@{owner}> Claude needs a decision", owner=owner))]
    for index, question in enumerate(asked):
        choices = question["options"]
        listing = "\n".join(
            f"• *{escape(c['label'])}*: {escape(c.get('description', ''))}" for c in choices
        )
        blocks.append(section(f"*{escape(question['question'])}*\n{listing}"[:DETAIL_LIMIT]))
        labels = [redact(c["label"])[:LABEL_LIMIT] for c in choices]
        if len(asked) == 1 and not question.get("multiSelect"):  # one tap answers
            picks = [button(text, f"pick-{n}", request) for n, text in enumerate(labels)]
            rows = batched(picks, ROW_LIMIT, strict=False)
            blocks += [{"type": "actions", "elements": [*row]} for row in rows]
        else:
            options = [
                {"text": {"type": "plain_text", "text": text}, "value": str(number)}
                for number, text in enumerate(labels)
            ]
            blocks.append(
                {
                    "type": "input",
                    "block_id": f"choice-{index}",
                    "optional": True,
                    "label": {"type": "plain_text", "text": t("Your choice")},
                    "element": {
                        "type": "checkboxes" if question.get("multiSelect") else "radio_buttons",
                        "action_id": "choice",
                        "options": options,
                    },
                }
            )
        blocks.append(
            {
                "type": "input",
                "block_id": f"other-{index}",
                "optional": True,
                "label": {"type": "plain_text", "text": t("Or your own answer")},
                "element": {"type": "plain_text_input", "action_id": "other"},
            }
        )
    blocks.append(
        {"type": "actions", "elements": [button(t("Send"), "answer", request, "primary")]}
    )
    return blocks


def read_answers(asked: list[dict[str, Any]], values: dict[str, Any]) -> dict[str, str] | None:
    """The form's answers by question text, or None while one is still missing."""
    answers: dict[str, str] = {}
    for index, question in enumerate(asked):
        other = values.get(f"other-{index}", {}).get("other", {}).get("value")
        choice = values.get(f"choice-{index}", {}).get("choice", {})
        picked = choice.get("selected_options") or [choice.get("selected_option")]
        labels = [question["options"][int(p["value"])]["label"] for p in picked if p]
        if other:  # goes with ticked or pressed options; a radio button cannot be cleared, so not
            labels = [*labels, other] if choice.get("selected_options") else [other]
        if not labels:
            return None
        answers[question["question"]] = ", ".join(labels)
    return answers


def slug(text: str) -> str:
    """A legal Slack channel name part; Turkish letters are kept readable."""
    folded = text.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosucgiosu")).lower()
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
