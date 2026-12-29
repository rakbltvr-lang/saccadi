"""The real Claude Code at the plan's usage limit: a local API answers for the plan, so this uses no
quota and no login."""

import asyncio
import itertools
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from conftest import World, until

from saccadi import session

pytestmark = pytest.mark.live
SECONDS = 60
AGENT_SECONDS = (2.0, 4.0)  # until the limit ends each of the two agents
WINDOW = "anthropic-ratelimit-unified"


class Plan:
    """The API of a plan that is used up once an agent has worked for a while."""

    def __init__(self, limited_from: int) -> None:
        self.limited_from = limited_from  # the main conversation's request that is refused
        self.resets = int(time.time()) + 3600
        self.asked = 0
        self.agents = itertools.count()
        self.ids = itertools.count()

    def headers(self, status: str) -> dict[str, str]:
        about = {"status": status, "reset": str(self.resets), "5h-status": status}
        about |= {"representative-claim": "five_hour", "5h-reset": str(self.resets)}
        about |= {"5h-utilization": "0.4" if status == "allowed" else "1.0"}
        return {f"{WINDOW}-{name}": value for name, value in about.items()}

    def refuse(self) -> web.Response:
        error = {"type": "error", "error": {"type": "rate_limit_error", "message": "limit"}}
        headers = {**self.headers("rejected"), "x-should-retry": "false"}
        return web.json_response(error, status=429, headers=headers)

    async def say(self, request: web.Request, block: dict[str, Any]) -> web.StreamResponse:
        answer = web.StreamResponse(
            headers={**self.headers("allowed"), "content-type": "text/event-stream"}
        )
        await answer.prepare(request)
        number = next(self.ids)
        text = block["type"] == "text"
        start = {"type": "text", "text": ""} if text else {**block, "id": f"toolu_{number}"}
        delta = (
            {"type": "text_delta", "text": block["text"]}
            if text
            else {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        )
        message = {"id": f"msg_{number}", "type": "message", "role": "assistant", "content": []}
        message |= {"model": "claude-opus-5-6", "stop_reason": None, "stop_sequence": None}
        message |= {"usage": {"input_tokens": 1, "output_tokens": 1}}
        why = {"stop_reason": "end_turn" if text else "tool_use", "stop_sequence": None}
        events: list[dict[str, Any]] = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": {**start, "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": why, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        if text:
            del events[1]["content_block"]["input"]
        for event in events:
            await answer.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        return answer

    async def messages(self, request: web.Request) -> web.StreamResponse:
        asked = json.dumps((await request.json())["messages"])
        if "MAIN-JOB" not in asked:
            if "SUB-JOB" not in asked:  # such as a title
                return await self.say(request, {"type": "text", "text": "okay"})
            await asyncio.sleep(AGENT_SECONDS[next(self.agents) % 2])
            return self.refuse()
        self.asked += 1
        if self.asked <= 2:
            job = {"description": "is", "prompt": "SUB-JOB", "subagent_type": "general-purpose"}
            job |= {"run_in_background": True}
            return await self.say(request, {"type": "tool_use", "name": "Agent", "input": job})
        if self.asked < self.limited_from:
            return await self.say(request, {"type": "text", "text": "waiting for the agents"})
        return self.refuse()


@pytest.fixture
async def plan(world: World, tmp_path: Path) -> AsyncIterator[Plan]:
    used = Plan(limited_from=3)

    async def nothing(_: web.Request) -> web.Response:
        return web.json_response({})

    api = web.Application(client_max_size=10**8)
    api.router.add_post("/v1/messages", used.messages)
    api.router.add_route("*", "/{path:.*}", nothing)
    runner = web.AppRunner(api)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()

    def client(options: ClaudeAgentOptions) -> ClaudeSDKClient:
        options.env = {
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{runner.addresses[0][1]}",
            "CLAUDE_CODE_OAUTH_TOKEN": "not-a-real-token",
            "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "NO_PROXY": "127.0.0.1",
        }
        return ClaudeSDKClient(options)

    await world.stop()
    world.factory = client
    await world.start()
    yield used
    await world.stop()
    await runner.cleanup()


@pytest.mark.parametrize("limited_from", [3, 4])  # the prompt's own request, or only a later one
async def test_work_goes_on_after_a_limit_that_also_ends_its_agents(
    world: World, plan: Plan, limited_from: int
) -> None:
    plan.limited_from = limited_from
    await world.slack.say(world.main, "MAIN-JOB")
    await until(lambda: world.slack.said("The usage limit is reached", world.main), SECONDS)
    [job] = world.store.jobs()
    assert (job.due_at, job.prompt) == (plan.resets + session.LIMIT_MARGIN, session.CONTINUE)
    session_now = world.slack.of("chat.postMessage", world.main)
    assert not any("✅ Done" in post["text"] for post in session_now)
