"""The owner is away: what the bridge does after a crash, a restart, sleep or a lost connection."""

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

import pytest
from claude_agent_sdk import SystemMessage
from conftest import OWNER, World, until

from saccadi import machine, silence
from saccadi.bridge import Bridge
from saccadi.chat import Chat
from saccadi.session import INTERRUPTED, Session


async def test_work_interrupted_by_a_crash_goes_on_by_itself(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.slack.said("⏳ Started", channel) and world.prompts == ["wait"])
    await world.crash()
    await world.start()
    await until(lambda: world.slack.said(f"answer: {INTERRUPTED}", channel))
    assert world.prompts[1].endswith("wait")
    assert world.connected[-1][1] == "sid-1"
    assert world.slack.said("Cut off", channel)
    await until(lambda: not world.store.setting(f"work:{channel}", ""))


async def test_a_message_given_to_running_work_is_not_forgotten(world: World) -> None:
    world.slow_steer = True
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.slack.say(channel, "and this too")
    await until(lambda: world.slack.said("Handed to the running work", channel))
    await world.stop()
    await world.start()
    again = await until(lambda: next((p for p in world.prompts if INTERRUPTED in p), ""))
    assert again.endswith("wait\n\nand this too")


async def test_work_that_ends_the_bridge_twice_is_not_started_again(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.stop()
    world.stuck = world.slow_steer = True  # the second run is interrupted too
    await world.start()
    await until(lambda: len(world.prompts) == 2)
    await world.slack.say(channel, "and this too")
    await until(lambda: len(world.prompts) == 3)
    await world.crash()
    world.stuck = world.slow_steer = False
    await world.start()
    await until(lambda: world.slack.said("cut off for the second time", channel))
    await until(lambda: world.slack.said("answer: and this too", channel))  # this one is new
    assert len(world.prompts) == 4


async def test_work_that_never_started_again_is_not_counted_as_twice(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.stop()
    world.may_connect.clear()
    await world.start()
    await until(lambda: len(world.connected) == 2)
    await world.crash()
    world.may_connect.set()
    await world.start()
    await until(lambda: world.slack.said(f"answer: {INTERRUPTED}", channel))
    assert not world.slack.said("second time", channel)


async def test_open_work_survives_an_end_before_it_was_taken_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.stop()

    async def restore(self: Bridge) -> None:  # as while Slack cannot be reached
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(Bridge, "restore", restore)
        await world.start()
        await world.stop()
    await world.start()
    await until(lambda: world.slack.said(f"answer: {INTERRUPTED}", channel))


async def test_a_stop_before_the_work_is_taken_up_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.stop()
    original, stopped = Bridge.restore, asyncio.Event()

    async def restore(self: Bridge) -> None:
        await stopped.wait()
        await original(self)

    monkeypatch.setattr(Bridge, "restore", restore)
    await world.start()
    await world.slack.say(channel, "!stop")
    await until(lambda: not world.store.setting(f"work:{channel}", ""))
    stopped.set()
    await world.slack.say(channel, "new")
    await until(lambda: world.slack.said("answer: new", channel))
    assert world.prompts == ["wait", "new"]


async def test_a_message_the_session_has_is_not_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    unread: list[object] = []
    original = Session.prompt

    async def prompt(self: Session, text: str) -> None:
        unread.append(world.store.unread())
        await original(self, text)

    monkeypatch.setattr(Session, "prompt", prompt)
    await world.slack.say(world.main, "hello")
    await until(lambda: unread)
    assert unread == [set()]


async def test_finished_work_is_closed_before_slack_is_told(world: World) -> None:
    open_work: list[str] = []
    original = Session._announce

    async def announce(self: Session, outcome: str, always: bool = False) -> None:
        open_work.append(world.store.setting(f"work:{self.row.channel}", ""))
        await original(self, outcome, always)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Session, "_announce", announce)
        await world.slack.say(world.main, "hello")
        await until(lambda: open_work)
    assert open_work == [""]


async def test_claudes_own_turn_that_died_does_not_come_back(world: World) -> None:
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("✅ Done", world.main))
    world.unasked.put_nowait(SystemMessage("init", {"session_id": "sid-1"}))
    await until(lambda: "by yourself" in world.store.setting(f"work:{world.main}", ""))
    world.unasked.put_nowait(None)
    await until(lambda: world.slack.said("was cut off", world.main))
    await until(lambda: not world.store.setting(f"work:{world.main}", ""))


async def test_an_old_shell_command_is_not_run(world: World) -> None:
    await until(lambda: world.store.setting("reached", ""))
    await world.stop()
    world.slack.write(world.main, "!sh echo old", ts=f"{time.time() - 400:.6f}")
    world.slack.write(world.main, "!sh echo fresh")
    await world.start()
    await until(lambda: world.slack.said("✅", world.main) and world.slack.said("fresh"))
    assert world.slack.said("Not run because", world.main)
    assert not world.slack.said("```\nold", world.main)


async def test_a_message_before_the_old_work_is_taken_up_survives_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.stop()
    world.may_connect.clear()

    async def restore(self: Bridge) -> None:
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(Bridge, "restore", restore)
        await world.start()
        await world.slack.say(channel, "new")
        await until(lambda: "new" in world.store.setting(f"work:{channel}", ""))
        await world.crash()
    world.may_connect.set()
    await world.start()
    await until(lambda: world.slack.said("answer: new", channel))
    assert INTERRUPTED in world.prompts[1] and world.prompts[2:] == ["new"]


async def test_work_cut_off_by_the_limit_is_planned_before_it_is_closed(world: World) -> None:
    planned: list[int] = []
    original = Session._edit_status

    async def edit(self: Session, text: str, ts: str = "") -> None:
        planned.append(len(world.store.jobs()))
        await original(self, text, ts)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Session, "_edit_status", edit)
        await world.slack.say(world.main, "limit")
        await until(lambda: world.slack.said("The usage limit is reached", world.main))
    assert planned == [1]


async def test_a_stop_cancels_the_plan_to_go_on_after_the_limit(world: World) -> None:
    await world.slack.say(world.main, "limit")
    await until(lambda: world.slack.said("The usage limit is reached", world.main))
    assert world.store.jobs()
    await world.slack.say(world.main, "!stop")
    await until(lambda: world.slack.said("I will not go on after the limit", world.main))
    assert not world.store.jobs()


async def test_a_stop_during_the_notice_of_planned_work_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, telling, free = Chat.answer, asyncio.Event(), asyncio.Event()

    async def answer(self: Chat, where: str, text: str) -> None:
        if "Planned work" in text:
            telling.set()
            await free.wait()
        await original(self, where, text)

    monkeypatch.setattr(Chat, "answer", answer)
    world.store.add_job(world.main, time.time() - 1, 60, "wait")
    await until(telling.is_set)
    await world.slack.say(world.main, "!stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", world.main))
    free.set()
    await world.slack.say(world.main, "last")
    await until(lambda: world.slack.said("answer: last", world.main))
    assert world.prompts in (["wait", "last"], ["last"])
    assert len(world.store.jobs()) == 1  # only this run was stopped


async def test_a_slow_notice_does_not_hold_up_other_planned_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    original = Chat.answer

    async def answer(self: Chat, where: str, text: str) -> None:
        if where == channel and "Planned work" in text:
            await asyncio.Event().wait()
        await original(self, where, text)

    monkeypatch.setattr(Chat, "answer", answer)
    world.store.add_job(channel, time.time() - 2, None, "slow")
    world.store.add_job(world.main, time.time() - 1, None, "report")
    await until(lambda: world.slack.said("answer: report", world.main))


async def test_a_stop_of_later_work_tells_that_the_plan_is_gone_too(world: World) -> None:
    await world.slack.say(world.main, "limit")
    await until(lambda: world.slack.said("The usage limit is reached", world.main))
    await world.slack.say(world.main, "wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.say(world.main, "!stop")
    await until(lambda: world.slack.said("I will not go on after the limit", world.main))
    assert not world.store.jobs()


async def test_a_plan_after_a_crash_at_the_limit_is_told(world: World) -> None:
    await world.slack.say(world.main, "limit crash")
    await until(lambda: world.slack.said("process died", world.main))
    await until(lambda: world.slack.said("The usage limit is reached", world.main))
    assert len(world.store.jobs()) == 1


async def test_an_old_shell_command_delivered_during_the_refusal_is_not_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await until(lambda: world.store.setting("reached", ""))
    await world.stop()
    ts = f"{time.time() - 400:.6f}"
    world.slack.write(world.main, "!sh echo old", ts=ts)
    original, free = Chat.post, asyncio.Event()

    async def post(self: Chat, where: str, text: str, *rest: Any) -> str:
        if "Not run because" in text:
            await free.wait()
        return await original(self, where, text, *rest)

    monkeypatch.setattr(Chat, "post", post)
    await world.start()
    await until(lambda: world.slack.said("now received", world.main))
    await world.slack.say(world.main, "!sh echo old", ts=ts)
    free.set()
    await until(lambda: world.slack.said("Not run because", world.main))
    await world.slack.say(world.main, "last")
    await until(lambda: world.slack.said("answer: last", world.main))
    assert not world.slack.said("✅\n", world.main) and "old" not in world.prompts[0]


async def test_stopped_old_work_is_not_said_to_go_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open(task="wait")
    await until(lambda: world.prompts)
    await world.stop()
    original, stopped = Bridge.restore, asyncio.Event()

    async def restore(self: Bridge) -> None:
        await stopped.wait()
        await original(self)

    monkeypatch.setattr(Bridge, "restore", restore)
    world.stuck = True
    await world.start()
    await world.slack.say(channel, "new")
    await until(lambda: len(world.prompts) == 2)
    await world.slack.say(channel, "!stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    stopped.set()
    await until(lambda: world.slack.said("Cut off", channel))
    await asyncio.sleep(0.1)
    assert not world.slack.said("go on with the work", channel)


async def test_a_channel_that_takes_no_post_does_not_hold_up_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.stop()
    world.slack.write(world.main, "main")
    world.slack.write(channel, "waiting")
    original = Chat.post

    async def post(self: Chat, where: str, *rest: Any) -> str:
        if where == world.main:
            raise OSError("no answer")
        return await original(self, where, *rest)

    monkeypatch.setattr(Chat, "post", post)
    await world.start()
    await until(lambda: world.slack.said("answer: waiting", channel))


async def test_one_unreadable_channel_does_not_hold_up_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.stop()
    world.slack.write(channel, "waiting")
    original = Chat.written_since

    async def written_since(self: Chat, where: str, since: float) -> list[dict[str, Any]]:
        if where == world.main:
            raise OSError("no answer")
        return await original(self, where, since)

    monkeypatch.setattr(Chat, "written_since", written_since)
    await world.start()
    await until(lambda: world.slack.said("answer: waiting", channel))


@pytest.mark.parametrize("task", ["hello", "wait"])
async def test_finished_and_stopped_work_stays_ended(world: World, task: str) -> None:
    channel = await world.open(task=task)
    await until(lambda: world.prompts)
    if task == "wait":
        await world.slack.command(channel, "stop")
        await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    else:
        await until(lambda: world.slack.said("✅ Done", channel))
    await until(lambda: not world.store.setting(f"work:{channel}", ""))
    await world.crash()
    await world.start()
    await world.slack.say(channel, "new")
    await until(lambda: world.slack.said("answer: new", channel))
    assert world.prompts == [task, "new"]


async def test_messages_written_while_away_are_taken_in_order_and_once(world: World) -> None:
    await until(lambda: world.store.setting("reached", ""))
    await world.stop()
    world.slack.write(world.main, "one")
    world.slack.write(world.main, "stranger", user="U0OTHER")
    world.slack.write(world.main, "bot", bot_id="B0BOT")
    world.slack.write(world.main, "joined", subtype="channel_join")
    world.slack.write(world.main, "second")
    await world.start()
    await until(lambda: world.slack.said("answer: second", world.main))
    assert world.slack.said("now received: 2", world.main)
    await until(lambda: not world.store.setting(f"work:{world.main}", ""))
    await world.stop()
    await world.start()
    await world.slack.say(world.main, "last")
    await until(lambda: world.slack.said("answer: last", world.main))
    assert world.prompts == ["one", "second", "last"]


async def test_answers_in_an_old_thread_are_taken_too(world: World) -> None:
    await until(lambda: world.store.setting("reached", ""))
    await world.stop()
    parent = f"{time.time() - 86400:.6f}"
    world.slack.write(
        world.main, "an old answer of claude", user="U0BOT", bot_id="B0BOT", ts=parent
    )
    world.slack.write(world.main, "to the channel")
    world.slack.write(world.main, "to the topic", thread_ts=parent)
    world.slack.write(world.main, "stranger", user="U0OTHER", thread_ts=parent)
    await world.start()
    await until(lambda: world.slack.said("answer: to the topic", world.main))
    assert world.prompts == ["to the channel", "to the topic"]


async def test_messages_missed_by_a_lost_connection_or_sleep_are_taken(world: World) -> None:
    await until(lambda: world.store.setting("reached", ""))
    world.slack.write(world.main, "while offline")
    await world.slack.hang_up()
    await until(lambda: world.slack.said("answer: while offline", world.main), 15)
    world.slack.write(world.main, "while asleep")
    world.store.set_setting("reached", str(time.time() - 4000))  # as after sleep, same connection
    await until(lambda: world.slack.said("answer: while asleep", world.main))
    assert world.slack.said("I am back", world.main)


async def test_a_history_that_cannot_be_read_is_tried_again(world: World) -> None:
    await until(lambda: world.store.setting("reached", ""))
    await world.stop()
    world.slack.write(world.main, "waiting")
    world.slack.fail["conversations.history"] = "ratelimited"
    await world.start()
    await until(lambda: world.slack.of("conversations.history", world.main)[2:])
    world.slack.fail.clear()
    await until(lambda: world.slack.said("answer: waiting", world.main))


async def test_an_answer_survives_a_short_loss_of_the_connection(world: World) -> None:
    world.slack.drop["chat.postMessage"] = 3
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("answer: hello", world.main), 20)


async def test_the_computer_stays_awake_only_while_work_runs(world: World) -> None:
    keeps: list[bool] = []
    original = machine.Awake.keep

    async def keep(self: machine.Awake, wanted: bool) -> None:
        await original(self, wanted)
        assert (self._holder is not None and self._holder.returncode is None) == wanted
        keeps.append(wanted)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(machine.Awake, "keep", keep)
        channel = await world.open(task="wait")
        await until(lambda: keeps and keeps[-1])
        await world.slack.command(channel, "stop")
        await until(lambda: not keeps[-1])


async def test_running_on_battery_is_told_once(world: World) -> None:
    world.reading = machine.Reading(500, 50, 40, 1.0, None, (80, "Discharging"))
    await until(lambda: world.slack.said("runs on battery (80%)", world.main))
    await asyncio.sleep(0.2)
    told = [d for d in world.slack.of("chat.postMessage", world.main) if "🔌" in d["text"]]
    assert len(told) == 1


SCHEDULE, UNSCHEDULE = "chat.scheduleMessage", "chat.deleteScheduledMessage"
LIST = "chat.scheduledMessages.list"


def leave_alarm(world: World, number: str, seconds: float, **changes: str) -> None:
    """What a run that ended without a trace of it left at Slack."""
    alarm = {"channel": world.main, "text": f"Since 10:00 {silence.WORDS}"}
    world.slack.scheduled[number] = alarm | {"post_at": time.time() + seconds} | changes


async def test_slack_holds_an_alarm_only_while_work_runs(world: World) -> None:
    await until(lambda: world.slack.of(LIST))
    await asyncio.sleep(0.1)
    assert len(world.slack.of(LIST)) == 1 and not world.slack.of(SCHEDULE)
    before = time.time()
    channel = await world.open(task="wait")
    [alarm] = await until(lambda: list(world.slack.scheduled.values()))
    assert alarm["channel"] == world.main
    assert before + 598 < float(alarm["post_at"]) < time.time() + 602
    assert f"<@{OWNER}>" in alarm["text"]
    assert f"{datetime.fromtimestamp(float(alarm['post_at']) - 600):%H:%M}" in alarm["text"]
    await asyncio.sleep(0.1)
    assert len(world.slack.of(SCHEDULE)) == 1  # not renewed on every tick
    await world.slack.command(channel, "stop")
    await until(lambda: not world.slack.scheduled)
    await world.idle(channel)
    world.slack.calls.clear()
    await asyncio.sleep(0.1)
    assert not world.slack.calls


async def test_the_next_alarm_is_there_before_the_old_one_goes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(silence, "RENEW_SECONDS", 0.0)
    await world.open(task="wait")
    await until(lambda: len(world.slack.of(UNSCHEDULE)) >= 2)
    calls = [method for method, _ in world.slack.calls if method in (SCHEDULE, UNSCHEDULE)]
    assert calls[:5] == [SCHEDULE, SCHEDULE, UNSCHEDULE, SCHEDULE, UNSCHEDULE]


async def test_alarms_left_by_a_crash_are_removed_though_nothing_works(world: World) -> None:
    await world.stop()
    leave_alarm(world, "Q1", 500)
    leave_alarm(world, "Q2", 550)
    leave_alarm(world, "Q3", 500, text="meeting")  # scheduled by Claude for the owner
    leave_alarm(world, "Q4", 500, channel="C0OTHER")
    await world.start()
    await until(lambda: list(world.slack.scheduled) == ["Q3", "Q4"])


async def test_an_alarm_too_late_to_delete_does_not_stop_the_next_one(world: World) -> None:
    await world.stop()
    leave_alarm(world, "Q1", 30)
    await world.start()
    await world.open(task="wait")
    await until(lambda: len(world.slack.scheduled) == 2)
    await asyncio.sleep(0.2)
    assert len(world.slack.scheduled) == 2
    assert len(world.slack.of(UNSCHEDULE)) <= 2  # not tried again and again


async def test_an_alarm_is_renewed_after_the_clock_was_set_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.open(task="wait")
    await until(lambda: world.slack.scheduled)
    clock = time.time
    monkeypatch.setattr(time, "time", lambda: clock() - 3600)
    monkeypatch.setattr(silence, "RENEW_SECONDS", 0.1)
    await until(lambda: len(world.slack.of(SCHEDULE)) >= 2)


async def test_a_restart_during_work_leaves_no_alarm(world: World) -> None:
    await world.open(task="wait")
    await until(lambda: world.slack.scheduled)
    await world.stop()
    assert not world.slack.scheduled


async def test_the_end_does_not_wait_long_for_the_alarm(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unschedule(self: Chat, channel: str, number: str) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(Chat, "unschedule", unschedule)
    monkeypatch.setattr(silence, "END_SECONDS", 0.1)
    await world.open(task="wait")
    await until(lambda: world.slack.scheduled)
    async with asyncio.timeout(2):
        await world.stop()


async def test_lost_answers_do_not_pile_up_alarms(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(silence, "RETRY_SECONDS", 0.0)
    world.slack.drop[SCHEDULE] = 1000  # Slack takes every one, but no answer arrives
    channel = await world.open(task="wait")
    await until(lambda: world.slack.scheduled)
    await asyncio.sleep(0.3)
    assert len(world.slack.scheduled) == 1
    with monkeypatch.context() as patch:
        patch.setattr(silence, "RENEW_SECONDS", 0.0)
        await until(lambda: len(world.slack.of(SCHEDULE)) >= 5)
    await until(lambda: len(world.slack.scheduled) == 1)
    await world.slack.command(channel, "stop")
    await until(lambda: not world.slack.scheduled)


@pytest.mark.parametrize("method", [SCHEDULE, LIST])
async def test_a_slack_that_refuses_disturbs_no_work_and_is_logged_once(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    await until(lambda: world.slack.of(LIST))
    monkeypatch.setattr(silence, "RETRY_SECONDS", 0.0)
    world.slack.fail[method] = "internal_error"
    await world.open(task="wait")
    await until(lambda: len(world.slack.of(method)) >= 4)
    world.store.add_job(world.main, time.time() - 1, None, "report")
    await until(lambda: world.slack.said("answer: report", world.main))
    failures = [r for r in caplog.records if r.name == silence.__name__]
    assert [r.levelno for r in failures] == [logging.ERROR]
    world.slack.fail.clear()
    await until(lambda: len(world.slack.scheduled) == 1)
