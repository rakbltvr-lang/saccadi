"""Tool approvals and questions that wait for the owner's click."""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    ToolPermissionContext,
)

from saccadi import cards, tools
from saccadi.chat import Chat
from saccadi.i18n import t
from saccadi.store import Store

log = logging.getLogger(__name__)

Decision = PermissionResultAllow | PermissionResultDeny


@dataclass
class Pending:
    channel: str
    tool: str
    data: dict[str, Any]
    rules: list[PermissionUpdate]
    detail: str
    future: asyncio.Future[tuple[Decision, str]]


class Approvals:
    def __init__(self, chat: Chat, store: Store) -> None:
        self._chat = chat
        self._store = store
        self._pending: dict[str, Pending] = {}

    def waiting(self, channel: str) -> bool:
        return any(p.channel == channel for p in self._pending.values())

    async def ask(
        self, channel: str, tool: str, data: dict[str, Any], context: ToolPermissionContext
    ) -> Decision:
        """Post a card and wait as long as it takes. The card is closed whatever happens."""
        request = uuid.uuid4().hex
        # Only rules Claude Code saves to the project: session-wide suggestions would also
        # switch the permission mode or add directories, which the button does not say.
        rules = [
            s
            for s in context.suggestions
            if s.type == "addRules"
            and s.behavior == "allow"
            and s.destination == "localSettings"
            # These ask each time.
            and not (tool.startswith(tools.PREFIX) or data.get("dangerouslyDisableSandbox"))
        ]
        detail = cards.tool_detail(tool, data)
        pending = Pending(
            channel, tool, data, rules, detail, asyncio.get_running_loop().create_future()
        )
        if tool == "AskUserQuestion":
            notice = "❓ " + cards.brief(" / ".join(q["question"] for q in data["questions"]))
            blocks = cards.questions(request, self._chat.owner, data["questions"])
        else:
            notice = "🔐 " + cards.brief(f"{tool}: {detail}")
            always = ", ".join(
                f"{r.tool_name}({r.rule_content})" if r.rule_content else r.tool_name
                for update in rules
                for r in update.rules or []
            )
            reason = context.decision_reason or context.description or ""
            blocks = cards.approval(request, self._chat.owner, tool, detail, reason, always or None)
        self._pending[request] = pending
        outcome = t("⚪ No longer valid: the session stopped")
        ts = ""
        try:
            if tool != "AskUserQuestion" and len(cards.redact(detail)) > cards.DETAIL_LIMIT:
                await self._chat.upload(channel, t("request.txt"), detail)
            if pending.future.done():  # stopped during the upload
                decision, outcome = pending.future.result()
                return decision
            ts = await self._chat.post(channel, f"<@{self._chat.owner}> {notice}", blocks)
            decision, outcome = await pending.future
            return decision
        finally:
            del self._pending[request]
            self._store.audit(channel, outcome, cards.redact(f"{tool}: {detail}"))
            if ts:
                closed = [b for b in blocks if b["type"] not in ("actions", "input")]
                try:
                    await self._chat.update(channel, ts, outcome, [*closed, cards.section(outcome)])
                except Exception:  # the decision stands; only the redraw is lost
                    log.exception("card not closed")

    def click(self, action: str, request: str, channel: str, values: dict[str, Any]) -> str | None:
        """Apply the owner's click; return a message when it could not be applied."""
        pending = self._pending.get(request)
        if pending is None or pending.channel != channel or pending.future.done():
            return t("This request is no longer valid. Claude asks again if need be.")
        decision: Decision
        if action.startswith("pick-"):  # the button of the only question's option
            choice = {"selected_options": [{"value": action.removeprefix("pick-")}]}
            action, values = "answer", {**values, "choice-0": {"choice": choice}}
        if action == "answer":
            asked = pending.data["questions"]
            answers = cards.read_answers(asked, values)
            if answers is None:
                return t("Choose an answer to every question or write your own.")
            decision = PermissionResultAllow(updated_input={**pending.data, "answers": answers})
            shown = "\n".join(f"*{cards.escape(a)}*" for a in answers.values())
            outcome = t("✅ Your answer: {answer}", answer=shown)[: cards.DETAIL_LIMIT]
        elif action == "deny":
            decision = PermissionResultDeny(message="The owner declined this action in Slack.")
            outcome = t("❌ Denied")
        elif action == "approve_always":
            decision = PermissionResultAllow(
                updated_input=pending.data, updated_permissions=pending.rules
            )
            outcome = t("✅ Always allowed in this project")
        else:
            decision = PermissionResultAllow(updated_input=pending.data)
            outcome = t("✅ Allowed")
        pending.future.set_result((decision, outcome))
        return None

    def cancel(self, channel: str) -> None:
        for pending in self._pending.values():
            if pending.channel == channel and not pending.future.done():
                denied = PermissionResultDeny(message="The owner stopped this turn.")
                pending.future.set_result((denied, t("⏹️ Stopped")))
