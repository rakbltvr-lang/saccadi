"""Background jobs, rewind and export with the real Claude Code. Run: uv run pytest -m live"""

import pytest
from conftest import World, until
from test_live import SECONDS, answers, live  # noqa: F401  (a fixture)
from test_live_control import finished, real  # noqa: F401  (a fixture)

pytestmark = pytest.mark.live
JOB = (
    "Run `sleep {}; echo MEL''ON > out.txt` with Bash and run_in_background true, end your turn at "
    "once and do not wait. When it has finished, read out.txt and reply with its word."
)


async def test_the_result_of_a_background_command_arrives_by_itself(real: World) -> None:  # noqa: F811
    channel = await real.open("alpha", JOB.format(12))
    await until(lambda: real.slack.said("background jobs: 1", channel), SECONDS)
    await until(lambda: real.slack.said("goes on by itself", channel), SECONDS)
    await until(lambda: "MELON" in answers(real.slack, channel), SECONDS)
    await until(lambda: real.slack.said("<@U0OWNER> ✅ Done", channel), SECONDS)


async def test_a_message_during_claudes_own_turn_is_answered(real: World) -> None:  # noqa: F811
    job = JOB.format(5) + " Before that reply, run `sleep 12` in the foreground."
    channel = await real.open("alpha", job)
    await until(lambda: real.slack.said("goes on by itself", channel), SECONDS)
    await real.slack.say(channel, "Also answer without tools: 40+2? Write the number.")
    await until(lambda: "42" in answers(real.slack, channel), SECONDS)
    await until(lambda: finished(real, channel) >= 2, SECONDS)
    await real.slack.say(channel, "Without tools, reply only: FIG")
    await until(lambda: "FIG" in answers(real.slack, channel), SECONDS)


async def test_rewind_takes_back_files_and_conversation(real: World) -> None:  # noqa: F811
    channel = await real.open("alpha", "Write the word one to a.txt with the Write tool.")
    await until(lambda: finished(real, channel) == 1, SECONDS)
    file = real.root / "alpha/a.txt"
    assert file.read_text().strip() == "one"
    await real.slack.say(channel, "Replace it with two, with the Write tool. My code is PEAR.")
    await until(lambda: finished(real, channel) == 2, SECONDS)
    assert file.read_text().strip() == "two"
    await real.stop()
    await real.start()
    await real.slack.command(channel, "rewind")
    _, number = await until(lambda: real.slack.card("rewind"))
    await real.slack.click(channel, "rewind", number)
    await until(lambda: real.slack.said("back to how they were", channel), 30)
    assert file.read_text().strip() == "one"
    ask = "Without tools: did I tell you a code? Reply with it, or only with NO."
    await real.slack.say(channel, ask)
    await until(lambda: "NO" in answers(real.slack, channel), SECONDS)
    await real.slack.command(channel, "export")
    texts = await until(
        lambda: [u["content"] for u in real.slack.of("upload") if u["content"].startswith("## You")]
    )
    assert "a.txt" in texts[0] and "PEAR" not in texts[0]


async def test_rewind_after_a_compaction_keeps_the_summary(real: World) -> None:  # noqa: F811
    channel = await real.open("alpha", "Remember the word APPLE. Without tools tell a short story.")
    await until(lambda: finished(real, channel) == 1, SECONDS)
    for turn, text in enumerate(("!compact", "Without tools reply: ONE", "And reply: TWO"), 2):
        await real.slack.say(channel, text)
        await until(lambda: finished(real, channel) == turn, SECONDS)  # noqa: B023
    await real.slack.command(channel, "rewind")
    await until(lambda: real.slack.card("rewind"))
    shown = str(real.slack.of("respond")[-1])
    assert "TWO" in shown and "ONE" not in shown and "being continued" not in shown
    _, number = real.slack.card("rewind") or ("", "")
    await real.slack.click(channel, "rewind", number)
    await until(lambda: real.slack.said("back before this message", channel), 30)
    await real.slack.say(channel, "Without tools: which word did I ask you to remember?")
    await until(lambda: finished(real, channel) == 5, SECONDS)
    assert "APPLE" in str(answers(real.slack, channel)[-400:])


async def test_mcp_lists_the_real_servers(real: World) -> None:  # noqa: F811
    channel = await real.open("alpha", "Without tools reply: OKAY")
    await until(lambda: finished(real, channel) == 1, SECONDS)
    await real.slack.command(channel, "mcp bridge")
    [answer] = await until(lambda: real.slack.of("respond")[1:])  # after that of `new`
    [block] = answer["blocks"]
    assert "*bridge* · 🟢 connected" in block["text"]["text"] and "accessory" not in block
