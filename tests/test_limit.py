"""Going on after the plan's usage limit. The messages are those of the real Claude Code 2.1.356
against a local API that answered 429, in the same order."""

import asyncio
import time

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    TextBlock,
)
from conftest import RESETS, World, at_limit, nothing_to_do, until

from saccadi import session

INIT = SystemMessage("init", {"session_id": "sid-1"})
REJECTED = RateLimitEvent(RateLimitInfo("rejected", resets_at=RESETS), "u", "sid-1")
ALLOWED = RateLimitEvent(RateLimitInfo("allowed", resets_at=RESETS), "u", "sid-1")
REFUSED = ResultMessage("success", 1, 1, True, 1, "sid-1", result="limit", origin=None)
FINE = ResultMessage("success", 1, 1, False, 1, "sid-1", result="fine")
TOLD = "The usage limit is reached"


def plans(world: World) -> list[str]:
    return [job.prompt for job in world.store.jobs()]


def told(world: World, text: str = TOLD) -> int:
    return sum(text in post["text"] for post in world.slack.of("chat.postMessage", world.main))


async def between_turns(world: World, *messages: object) -> None:
    """What Claude Code sends while no prompt runs."""
    if not world.prompts:
        await world.slack.say(world.main, "hello")
        await until(lambda: world.slack.said("✅ Done", world.main))
        await world.idle(world.main)
    for message in messages:
        world.unasked.put_nowait(message)
    await until(world.unasked.empty)


async def test_the_end_of_agents_after_the_limit_does_not_count_as_finished(world: World) -> None:
    await world.slack.say(world.main, "limit with agents")
    await until(lambda: told(world))
    assert plans(world) == [session.CONTINUE]
    assert not world.slack.said("✅ Done", world.main)


async def test_a_turn_of_claude_goes_on_when_the_limit_was_told_before_it(world: World) -> None:
    await between_turns(world, REJECTED, INIT, at_limit(), REFUSED)
    await until(lambda: told(world))
    [job] = world.store.jobs()
    assert (job.due_at, job.prompt) == (RESETS + 60, session.CONTINUE)


async def test_more_agents_that_the_limit_ends_are_told_once(world: World) -> None:
    await between_turns(world, REJECTED, INIT, at_limit(), REFUSED)
    await until(lambda: told(world))
    # Claude Code does not repeat the event, and at the end not even the refusal.
    await between_turns(world, INIT, at_limit(), REFUSED, INIT, nothing_to_do("sid-1"))
    await world.idle(world.main)
    assert plans(world) == [session.CONTINUE] and told(world) == 1
    assert told(world, "✅ Done:") == 0


async def test_an_agent_the_limit_ends_plans_even_when_claude_does_nothing(world: World) -> None:
    await between_turns(world, REJECTED, INIT, nothing_to_do("sid-1"))
    await until(lambda: told(world))
    assert plans(world) == [session.CONTINUE]


async def test_a_prompt_during_a_known_limit_is_planned_too(world: World) -> None:
    await between_turns(world, REJECTED)
    await world.slack.say(world.main, "refused")
    await until(lambda: told(world))
    assert plans(world) == [session.CONTINUE]


async def test_work_that_ends_well_after_the_limit_of_an_agent_is_not_planned(
    world: World,
) -> None:
    answer = AssistantMessage([TextBlock("done with another model")], "fake")
    await between_turns(world, REJECTED, INIT, answer, FINE)
    await until(lambda: world.slack.said("✅ Done: done with another model", world.main))
    assert not plans(world)


async def test_an_agent_that_ends_after_the_limit_is_over_plans_nothing(world: World) -> None:
    await between_turns(world, REJECTED, ALLOWED, INIT, nothing_to_do("sid-1"))
    await world.idle(world.main)
    assert not plans(world) and not told(world)


async def test_a_stop_of_planned_work_holds_when_more_agents_end(world: World) -> None:
    await between_turns(world, REJECTED, INIT, at_limit(), REFUSED)
    await until(lambda: told(world))
    await world.slack.say(world.main, "!stop")
    await until(lambda: told(world, "I will not go on after the limit"))
    await between_turns(world, INIT, at_limit(), REFUSED, INIT, nothing_to_do("sid-1"))
    await world.idle(world.main)
    assert not plans(world) and told(world) == 1
    assert not told(world, "✅ Done:")
    await world.slack.say(world.main, "refused")  # new work of the owner is planned again
    await until(lambda: plans(world) == [session.CONTINUE])


async def test_planned_work_waits_for_the_end_of_the_limit_and_runs_once(world: World) -> None:
    await world.slack.say(world.main, "limit")
    await until(lambda: told(world))
    due = time.time() - 3 * 3600 - 5  # it came due four times
    world.store.add_job(world.main, due, 60, "hourly check")
    await asyncio.sleep(0.1)
    assert world.prompts == ["limit"]
    [going_on] = [job for job in world.store.jobs() if job.prompt == session.CONTINUE]
    with world.store._db:
        world.store._db.execute("update jobs set due_at = 1 where id = ?", (going_on.id,))
    await until(lambda: "hourly check" in world.prompts)
    await asyncio.sleep(0.1)
    assert world.prompts == ["limit", session.CONTINUE, "hourly check"]
    [job] = world.store.jobs()
    assert job.due_at == due + 4 * 3600  # still at the same minute


async def test_a_repeating_prompt_is_not_given_again_while_it_still_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.slack.say(world.main, "slow tool")
    await until(lambda: world.prompts)
    world.slow_steer = True
    number = world.store.add_job(world.main, time.time() - 1, 5, "check")
    await until(lambda: "check" in world.prompts)
    with world.store._db:
        world.store._db.execute("update jobs set due_at = 1 where id = ?", (number,))
    await until(lambda: world.store.jobs()[0].due_at > time.time())
    await asyncio.sleep(0.05)
    assert world.prompts == ["slow tool", "check"]
    posts = [p for p in world.slack.of("chat.postMessage") if "Planned" in str(p)]
    assert len(posts) == 1


async def test_a_stop_before_the_plan_exists_holds_too(world: World) -> None:
    await between_turns(world, REJECTED)
    await world.slack.say(world.main, "!stop")
    await until(lambda: world.slack.said("No work is running here", world.main))
    await between_turns(world, INIT, at_limit(), REFUSED)
    await world.idle(world.main)
    assert not plans(world) and not told(world)


async def test_a_plan_the_owner_cancelled_is_not_made_again(world: World) -> None:
    await between_turns(world, REJECTED, INIT, at_limit(), REFUSED)
    await until(lambda: told(world))
    await world.slack.command(world.main, f"cancel {world.store.jobs()[0].id}")
    await until(lambda: not plans(world))
    await between_turns(world, INIT, nothing_to_do("sid-1"))
    await world.idle(world.main)
    assert not plans(world) and told(world) == 1


async def test_news_of_another_limit_does_not_hide_the_one_in_force(world: World) -> None:
    other = RateLimitEvent(RateLimitInfo("allowed", rate_limit_type="five_hour"), "u", "sid-1")
    await between_turns(world, REJECTED, other, INIT, nothing_to_do("sid-1"))
    await until(lambda: told(world))
    assert plans(world) == [session.CONTINUE]


async def test_planned_work_runs_when_claude_works_again_before_the_limit_ends(
    world: World,
) -> None:
    await world.slack.say(world.main, "limit")
    await until(lambda: told(world))
    world.store.add_job(world.main, time.time() - 1, None, "report")
    await asyncio.sleep(0.1)
    assert "report" not in world.prompts
    await world.slack.say(world.main, "hello")  # such as after a change of the model
    await until(lambda: "report" in world.prompts)


async def test_a_repeating_prompt_is_not_taken_for_a_longer_one(world: World) -> None:
    await world.slack.say(world.main, "slow tool")
    await until(lambda: world.prompts)
    world.store.add_job(world.main, time.time() - 1, 5, "slow")
    await until(lambda: "slow" in world.prompts)


async def test_a_stop_before_the_result_of_a_limited_turn_holds_planned_prompts(
    world: World,
) -> None:
    await world.slack.say(world.main, "hello")  # Claude worked before the limit
    await until(lambda: world.slack.said("answer: hello", world.main))
    await world.slack.say(world.main, "watch")
    await until(lambda: "watch" in world.prompts)
    world.during.put_nowait(REJECTED)
    await asyncio.sleep(0.1)
    await world.slack.say(world.main, "!stop")
    await asyncio.sleep(0.1)
    world.during.put_nowait(None)
    await until(lambda: world.slack.said("Stopped.", world.main))
    world.store.add_job(world.main, time.time() - 1, None, "report")
    await asyncio.sleep(0.2)
    assert "report" not in world.prompts and plans(world) == ["report"]


async def test_a_stop_during_the_limit_does_not_let_a_held_prompt_plan_it_again(
    world: World,
) -> None:
    await world.slack.say(world.main, "limit")
    await until(lambda: told(world))
    world.store.add_job(world.main, time.time() - 1, None, "refused")
    await world.slack.say(world.main, "!stop")
    await until(lambda: told(world, "I will not go on after the limit"))
    await asyncio.sleep(0.1)
    assert world.prompts == ["limit"] and plans(world) == ["refused"]
