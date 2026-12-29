"""Claude Code sessions the owner started outside Slack: what runs, what can be continued."""

import asyncio
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import SDKSessionInfo, SessionMessage, get_session_messages, list_sessions

from saccadi.i18n import t
from saccadi.machine import run

LONG_TURN_SECONDS = 60.0  # shorter work ends before the owner has looked away
RECENT = 10
HOME = Path.home()
TITLE = 150
SUMMARY = "This session is being continued"  # how a compacted conversation starts
# Notices that Claude Code keeps as the user's messages.
NOT_OWNER = ("<", "[Request interrupted")


@dataclass(frozen=True)
class Live:
    session_id: str
    name: str
    cwd: Path
    status: str  # busy, waiting or idle


async def live() -> list[Live]:
    """Sessions with a running process, as Claude Code itself reports them."""
    code, output = await run("claude", "agents", "--json")
    if code != 0:  # guessing "none" could put two writers on one conversation
        raise RuntimeError(f"claude agents failed with exit code {code}")
    return [
        Live(s["sessionId"], s.get("name") or Path(s["cwd"]).name, Path(s["cwd"]), s["status"])
        for s in json.loads(output)
        if s.get("sessionId") and s.get("status")
    ]


async def recent(cwd: Path | None, skip: set[str]) -> list[SDKSessionInfo]:
    """The newest conversations on this computer that no Slack channel drives."""
    found = await asyncio.to_thread(list_sessions, str(cwd) if cwd else None)
    return [s for s in found if s.session_id not in skip and s.cwd and Path(s.cwd).is_dir()][
        :RECENT
    ]


@dataclass(frozen=True)
class Said:
    """A message of the owner in a conversation, and Claude's last one before it."""

    number: str
    before: str | None
    text: str

    @property
    def title(self) -> str:
        return " ".join(self.text.partition("\n\n")[0].split())[:TITLE]


def _words(entry: SessionMessage) -> str:
    content = entry.message.get("content")
    if isinstance(content, str):
        return content.strip()
    texts = [b["text"] for b in content or [] if b.get("type") == "text"]
    return "\n\n".join(t for t in texts if t.strip())


async def said(session_id: str, until: str = "") -> list[Said]:
    """What the owner wrote, up to a message the conversation was rewound to.

    Right after a compaction there is no message of Claude's to go back to, so what the owner wrote
    there is left out: going "before" it would lose the summary.
    """
    found, before, compacted = [], None, False
    for entry in await asyncio.to_thread(get_session_messages, session_id):
        if entry.type == "assistant":
            before = entry.uuid
            if before == until:
                break
        elif (text := _words(entry)).startswith(SUMMARY):
            before, compacted = None, True
        elif text and not text.startswith(NOT_OWNER) and (before or not compacted):
            found.append(Said(entry.uuid, before, text))
    return found


async def transcript(session_id: str, until: str = "") -> str:
    parts = []
    for entry in await asyncio.to_thread(get_session_messages, session_id):
        text = _words(entry)
        if text and (entry.type == "assistant" or not text.startswith(NOT_OWNER)):
            parts.append(f"## {'Claude' if entry.type == 'assistant' else t('You')}\n\n{text}")
        if until and entry.uuid == until:
            break
    return "\n\n".join(parts)


def _settings(cwd: Path) -> list[tuple[Path, dict[str, Any]]]:
    files = [
        Path("/etc/claude-code/managed-settings.json"),
        HOME / ".claude/settings.json",
        cwd / ".claude/settings.json",
        cwd / ".claude/settings.local.json",
    ]
    return [(f, json.loads(f.read_text())) for f in files if f.is_file()]


def permissions(cwd: Path) -> str:
    """The permission rules in effect in a folder, by the file that holds them."""
    parts = []
    for file, settings in _settings(cwd):
        rules = settings.get("permissions", {})
        lines = [f"{kind}: {r}" for kind in ("deny", "ask", "allow") for r in rules.get(kind, [])]
        if lines:
            parts.append("\n".join([f"# {file}", *lines]))
    return "\n\n".join(parts)


def hooks(cwd: Path) -> str:
    """The hooks set in settings files; those of plugins are not in them."""
    parts = []
    for file, settings in _settings(cwd):
        lines = [
            f"{event} {group.get('matcher') or '*'}: {hook.get('command') or hook.get('type')}"
            for event, groups in settings.get("hooks", {}).items()
            for group in groups
            for hook in group.get("hooks", [])
        ]
        if settings.get("disableAllHooks"):
            lines.insert(0, "⚠️ disableAllHooks: true")
        if lines:
            parts.append("\n".join([f"# {file}", *lines]))
    return "\n\n".join(parts)


def memory(cwd: Path) -> list[Path]:
    """The instruction and memory files Claude Code reads in a folder."""
    notes = HOME / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / "memory"
    names = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
    found = [folder / name for folder in [*reversed(cwd.parents), cwd] for name in names]
    found = [HOME / ".claude/CLAUDE.md", *found, *sorted(notes.glob("*.md"))]
    # A project could link such a name to any private file.
    return [f for f in dict.fromkeys(found) if f.is_file() and f.resolve().suffix == ".md"]


async def last_words(session_id: str) -> str:
    """Claude's last answer, so the owner knows where a continued conversation stands."""
    messages = await asyncio.to_thread(get_session_messages, session_id)
    for entry in reversed(messages):
        if entry.type == "assistant" and (text := _words(entry)):
            return text
    return ""


class Watch:
    """Turns two looks at the running sessions into news worth a message."""

    def __init__(self) -> None:
        self._seen: dict[str, tuple[str, float]] = {}  # status and since when

    def news(self, sessions: list[Live]) -> list[tuple[Live, str]]:
        now = time.monotonic()
        found = []
        current: dict[str, tuple[str, float]] = {}
        for session in sessions:
            status, since = self._seen.get(session.session_id, ("", now))
            if session.status == status:
                current[session.session_id] = (status, since)
                continue
            current[session.session_id] = (session.status, now)
            if not status:
                continue  # first look: nothing happened yet
            if session.status == "waiting":
                found.append((session, t("🔐 waits for your answer")))
            elif session.status == "idle" and now - since >= LONG_TURN_SECONDS:
                found.append((session, t("✅ has finished its work")))
        self._seen = current
        return found
