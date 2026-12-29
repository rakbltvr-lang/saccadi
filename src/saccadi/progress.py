"""What the status message shows of a running turn: its latest tool calls and its subagents."""

from collections import deque
from collections.abc import Container
from typing import Any

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    AssistantMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    ToolUseBlock,
)

from saccadi import cards
from saccadi.i18n import t

# All lines at their longest stay below Slack's 3000 characters for one section.
LINE_LENGTH = 120
NAME_LENGTH = 50  # of a subagent, so that its tool still fits the line
STEPS = 6
AGENTS = 5


def _short(text: str, limit: int = LINE_LENGTH) -> str:
    """One line, ready to post."""
    line = " ".join(cards.redact(text).split())[:limit]  # masked first: a cut token is not seen
    while len(shown := cards.escape(line)) > limit:
        line = line[:-1]
    return shown


class Progress:
    def __init__(self) -> None:
        self._steps: deque[str] = deque(maxlen=STEPS)
        self._agents: dict[str, tuple[str, str]] = {}  # description and latest tool, by task id

    def start(self, background: Container[str]) -> None:
        """A new turn; only subagents that run in the background outlive the last one."""
        self._steps.clear()
        self._agents = {n: agent for n, agent in self._agents.items() if n in background}

    def hear(self, message: Any) -> None:
        if isinstance(message, TaskStartedMessage):
            if message.task_type == "local_agent":  # commands come as tasks too
                self._agents[message.task_id] = _short(message.description, NAME_LENGTH), ""
        elif isinstance(message, TaskProgressMessage):
            if message.task_id in self._agents:
                name, _ = self._agents[message.task_id]
                tool = f"{message.last_tool_name or ''} {message.description}"
                self._agents[message.task_id] = name, _short(tool, LINE_LENGTH - NAME_LENGTH)
        elif isinstance(message, TaskNotificationMessage | TaskUpdatedMessage):
            if message.status in TERMINAL_TASK_STATUSES:  # either of the two may be missing
                self._agents.pop(message.task_id, None)
        elif isinstance(message, AssistantMessage) and not message.parent_tool_use_id:
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    data = block.input
                    detail = data.get("description") or data.get("file_path") or data.get("command")
                    name = block.name.removeprefix("mcp__").replace("__", ": ")
                    self._steps.append(_short(f"{name} {detail or ''}"))

    def text(self) -> str:
        agents = [" · ".join(filter(None, ("🤖 " + a[0], a[1]))) for a in self._agents.values()]
        steps = [f"• {step}" for step in self._steps]
        if (left := len(agents) - AGENTS) > 0:
            agents[AGENTS:] = [t("… and {count} more agents", count=left)]
        return "\n".join([*steps, *agents])
