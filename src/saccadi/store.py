"""SQLite record of which channel drives which session, planned prompts, and what was done."""

import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
create table if not exists sessions (
    channel text primary key,
    kind text not null check (kind in ('main', 'project')),
    name text not null,
    cwd text not null,
    session_id text,
    opened_at text not null,
    closed_at text
);
create table if not exists handled (
    channel text not null, ts text not null, primary key (channel, ts)
);
create table if not exists audit (
    at text not null, channel text not null, action text not null, detail text not null
);
create table if not exists jobs (
    id integer primary key, channel text not null, due_at real not null,
    repeat_minutes integer, prompt text not null
);
create table if not exists settings (key text primary key, value text not null);
create table if not exists unread (
    channel text not null, ts text not null, primary key (channel, ts)
);
create table if not exists reports (
    id integer primary key autoincrement, channel text not null, kind text not null,
    text text not null
);
create table if not exists pulls (
    url text primary key, channel text not null, ts text not null, shown text not null,
    since real not null
);
"""
SESSION_NOTES = ("work", "report", "wakes")  # settings of an open session, by its channel
SESSION_SETTINGS = ("model", "effort", "mode")  # columns added after the first release


@dataclass(frozen=True)
class Row:
    channel: str
    kind: str
    name: str
    cwd: Path
    session_id: str | None = None
    model: str | None = None
    effort: str | None = None
    mode: str | None = None


@dataclass(frozen=True)
class Job:
    id: int
    channel: str
    due_at: float
    repeat_minutes: int | None
    prompt: str


@dataclass(frozen=True)
class Report:
    id: int
    channel: str
    kind: str
    text: str


@dataclass(frozen=True)
class Pull:
    """The card of a pull request."""

    url: str
    channel: str
    ts: str  # of the message
    shown: str  # what it said last
    since: float  # followed from then on; 0 when nothing more is expected


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Store:
    def __init__(self, path: Path | str) -> None:
        self._db = sqlite3.connect(path)
        self._db.executescript(SCHEMA)
        present = {column[1] for column in self._db.execute("pragma table_info(sessions)")}
        for column in SESSION_SETTINGS:
            if column not in present:
                self._db.execute(f"alter table sessions add column {column} text")

    def add(self, row: Row) -> Row:
        with self._db:
            self._db.execute(
                "insert into sessions (channel, kind, name, cwd, session_id, opened_at) "
                "values (?, ?, ?, ?, ?, ?)",
                (row.channel, row.kind, row.name, str(row.cwd), row.session_id, _now()),
            )
        return row

    def open_sessions(self) -> list[Row]:
        rows = self._db.execute(
            "select channel, kind, name, cwd, session_id, model, effort, mode from sessions "
            "where closed_at is null order by opened_at"
        )
        return [Row(c, k, n, Path(d), *rest) for c, k, n, d, *rest in rows]

    def save(self, row: Row, **changes: str | None) -> Row:
        """Store a session's new id or settings and return the changed row."""
        changed = replace(row, **changes)  # type: ignore[arg-type]
        with self._db:
            self._db.execute(
                "update sessions set session_id = ?, model = ?, effort = ?, mode = ? "
                "where channel = ?",
                (changed.session_id, changed.model, changed.effort, changed.mode, row.channel),
            )
        return changed

    def close_session(self, channel: str) -> None:
        with self._db:
            self._db.execute(
                "update sessions set closed_at = ? where channel = ?", (_now(), channel)
            )
            self._db.execute("delete from jobs where channel = ?", (channel,))
            for name in SESSION_NOTES:
                self._db.execute("delete from settings where key = ?", (f"{name}:{channel}",))
            self._db.execute("update pulls set since = 0 where channel = ?", (channel,))

    def claim(self, channel: str, ts: str) -> bool:
        """True the first time a message is seen: Slack redelivers events it thinks were lost."""
        with self._db:
            return bool(
                self._db.execute(
                    "insert or ignore into handled values (?, ?)", (channel, ts)
                ).rowcount
            )

    def claimed(self, channel: str, ts: str) -> bool:
        query = "select 1 from handled where channel = ? and ts = ?"
        return self._db.execute(query, (channel, ts)).fetchone() is not None

    def start_reading(self, channel: str, ts: str) -> None:
        with self._db:
            self._db.execute("insert or ignore into unread values (?, ?)", (channel, ts))

    def finish_reading(self, channel: str, ts: str | None = None) -> None:
        """One message, or all of a channel, reached the session or was given up."""
        with self._db:
            self._db.execute(
                "delete from unread where channel = ? and ts = coalesce(?, ts)", (channel, ts)
            )

    def unread(self) -> set[str]:
        """Channels with a message that was being read when the bridge ended."""
        query = "select channel from unread where (channel, ts) in (select * from handled)"
        return {row[0] for row in self._db.execute(query)}

    def unread_quotes(self) -> set[str]:
        """The same for a message from elsewhere, which is never claimed."""
        query = "select channel from unread where (channel, ts) not in (select * from handled)"
        return {row[0] for row in self._db.execute(query)}

    def release_unread(self) -> None:
        """Let messages that were still being read be claimed again by the next run.

        What was never claimed is in no session's channel: it stays, so that the owner is told.
        """
        with self._db:
            released = self._db.execute(
                "delete from handled where (channel, ts) in (select * from unread) returning *"
            ).fetchall()
            self._db.executemany("delete from unread where channel = ? and ts = ?", released)

    def audit(self, channel: str, action: str, detail: str = "") -> None:
        with self._db:
            self._db.execute(
                "insert into audit values (?, ?, ?, ?)", (_now(), channel, action, detail)
            )

    def add_job(self, channel: str, due_at: float, repeat_minutes: int | None, prompt: str) -> int:
        with self._db:
            cursor = self._db.execute(
                "insert into jobs (channel, due_at, repeat_minutes, prompt) values (?, ?, ?, ?)",
                (channel, due_at, repeat_minutes, prompt),
            )
        return int(cursor.lastrowid or 0)

    def jobs(self, due_before: float = float("inf")) -> list[Job]:
        rows = self._db.execute(
            "select id, channel, due_at, repeat_minutes, prompt from jobs "
            "where due_at <= ? order by due_at",
            (due_before,),
        )
        return [Job(*row) for row in rows]

    def finish_job(self, job: Job, now: float) -> None:
        """Drop a one-off; move a repeating job past now, so missed runs do not pile up."""
        if not job.repeat_minutes:
            self.delete_job(job.id)
            return
        step = job.repeat_minutes * 60
        due = job.due_at + step * (int((now - job.due_at) // step) + 1)
        with self._db:
            self._db.execute("update jobs set due_at = ? where id = ?", (due, job.id))

    def delete_job(self, job_id: int) -> bool:
        with self._db:
            return bool(self._db.execute("delete from jobs where id = ?", (job_id,)).rowcount)

    def add_report(self, channel: str, kind: str, text: str) -> None:
        with self._db:
            self._db.execute(
                "insert into reports (channel, kind, text) values (?, ?, ?)", (channel, kind, text)
            )

    def reports(self) -> list[Report]:
        rows = self._db.execute("select id, channel, kind, text from reports order by id")
        return [Report(*row) for row in rows]

    def delete_reports(self, ids: list[int]) -> None:
        with self._db:
            self._db.executemany("delete from reports where id = ?", [(number,) for number in ids])

    def pull(self, url: str) -> Pull | None:
        query = "select url, channel, ts, shown, since from pulls where url = ?"
        found = self._db.execute(query, (url,)).fetchone()
        return Pull(*found) if found else None

    def pulls(self, since: float) -> list[Pull]:
        query = "select url, channel, ts, shown, since from pulls where since > ?"
        return [Pull(*row) for row in self._db.execute(query, (since,))]

    def save_pull(self, pull: Pull) -> None:
        with self._db:
            self._db.execute(
                "insert or replace into pulls (url, channel, ts, shown, since) "
                "values (?, ?, ?, ?, ?)",
                (pull.url, pull.channel, pull.ts, pull.shown, pull.since),
            )

    def setting(self, key: str, default: str) -> str:
        found = self._db.execute("select value from settings where key = ?", (key,)).fetchone()
        return str(found[0]) if found else default

    def set_setting(self, key: str, value: str) -> None:
        with self._db:
            self._db.execute("insert or replace into settings values (?, ?)", (key, value))

    def close(self) -> None:
        self._db.close()
