"""The owner's journeys, driven through a local Slack over real HTTP and WebSocket."""

import json
from typing import Any

import pytest
from claude_agent_sdk import PermissionUpdate
from claude_agent_sdk.types import PermissionRuleValue
from conftest import OWNER, World, until

from saccadi import cards, config, session

RULE = PermissionUpdate(
    "addRules", [PermissionRuleValue("Bash", "make:*")], "allow", destination="localSettings"
)
MODE = PermissionUpdate("setMode", mode="acceptEdits", destination="session")
QUESTION = {
    "question": "Which colour?",
    "options": [{"label": "Blue", "description": "a"}, {"label": "Green", "description": "b"}],
    "multiSelect": False,
}


async def test_first_start_creates_a_private_main_channel_with_the_owner(world: World) -> None:
    [created] = world.slack.of("conversations.create")
    assert created["name"] == "cc-main"
    assert str(created["is_private"]).lower() in ("1", "true")
    assert world.slack.of("conversations.invite", world.main)[0]["users"] == OWNER


async def test_new_opens_a_channel_in_the_project_and_runs_the_task(world: World) -> None:
    channel = await world.open("alpha", "Fix this bug")
    await until(lambda: world.slack.said("answer: Fix this bug", channel))
    await until(lambda: world.slack.said("✅ Done", channel))
    assert world.slack.of("conversations.create")[-1]["name"] == "cc-alpha-fix-this-bug"
    assert world.connected[-1][0] == str(world.root / "alpha")


async def test_a_message_continues_the_same_session(world: World) -> None:
    channel = await world.open()
    await world.slack.say(channel, "look &lt;b&gt; <https://x.dev|x.dev>")
    await until(lambda: "look <b> https://x.dev" in world.prompts)
    assert len(world.connected) == 1


@pytest.mark.parametrize("name", ["nope", "..", ".hidden", "/etc", "alpha/../beta"])
async def test_only_folders_in_the_projects_root_can_be_opened(world: World, name: str) -> None:
    await world.slack.command(world.main, f"new {name} hello")
    await until(lambda: world.slack.said("There is no project"))
    assert len(world.store.open_sessions()) == 1


async def test_strangers_cannot_prompt_command_or_click(world: World) -> None:
    world.tools["tool"] = ("Bash", {"command": "make"}, [])
    channel = await world.open(task="tool")
    _, request = await until(lambda: world.slack.card("approve_once", channel))
    await world.slack.click(channel, "approve_once", request, user="U0OTHER")
    await world.slack.say(channel, "intrusion", user="U0OTHER")
    await world.slack.command(world.main, "new beta intrusion", user="U0OTHER")
    await world.slack.click(channel, "deny", request)  # the owner's click still decides
    await until(lambda: world.slack.said("refused", channel))
    assert world.prompts == ["tool"]
    assert len(world.store.open_sessions()) == 2


async def test_unknown_channels_and_redelivered_messages_do_nothing(world: World) -> None:
    await world.slack.say("C0ELSE", "hello")
    await world.slack.say(world.main, "one", ts="77.7")
    await world.slack.say(world.main, "one", ts="77.7")
    await world.slack.say(world.main, "two")
    await until(lambda: "two" in world.prompts)
    assert world.prompts == ["one", "two"]


@pytest.mark.parametrize(
    ("action", "reply", "rules"),
    [
        ("approve_once", "allowed", None),
        ("approve_always", "allowed", [RULE]),
        ("deny", "refused", 0),
    ],
)
async def test_buttons_decide_a_tool_call(
    world: World, action: str, reply: str, rules: Any
) -> None:
    world.tools["tool"] = ("Bash", {"command": "make all"}, [RULE, MODE])
    channel = await world.open(task="tool")
    _, request = await until(lambda: world.slack.card(action, channel))
    assert world.slack.said("make all", channel)
    await world.slack.click(channel, action, request)
    await until(lambda: world.slack.said(reply, channel))
    if rules != 0:
        assert world.decisions[0].updated_permissions == rules
    assert all(b["type"] != "actions" for b in world.slack.of("chat.update", channel)[0]["blocks"])
    await world.slack.click(channel, action, request)
    await until(lambda: world.slack.said("no longer valid"))


async def test_always_is_not_offered_without_a_saved_rule(world: World) -> None:
    world.tools["tool"] = ("Bash", {"command": "make"}, [MODE])
    channel = await world.open(task="tool")
    await until(lambda: world.slack.card("approve_once", channel))
    assert world.slack.card("approve_always", channel) is None


async def test_a_long_request_is_attached_in_full(world: World) -> None:
    command = "echo " + "x" * 5000 + " END"
    world.tools["tool"] = ("Bash", {"command": command}, [])
    channel = await world.open(task="tool")
    await until(lambda: world.slack.card("approve_once", channel))
    assert world.slack.of("upload")[0]["content"].endswith("END")
    assert world.slack.said("the attached file has all of it", channel)


async def test_the_decision_survives_a_failed_card_update(world: World) -> None:
    world.tools["tool"] = ("Bash", {"command": "make"}, [])
    channel = await world.open(task="tool")
    _, request = await until(lambda: world.slack.card("approve_once", channel))
    world.slack.fail["chat.update"] = "internal_error"
    await world.slack.click(channel, "approve_once", request)
    await until(lambda: world.slack.said("allowed", channel))


async def test_questions_are_answered_from_the_form(world: World) -> None:
    several = {**QUESTION, "question": "Which sizes?", "multiSelect": True}
    world.tools["ask"] = ("AskUserQuestion", {"questions": [QUESTION, several]}, [])
    channel = await world.open(task="ask")
    _, request = await until(lambda: world.slack.card("answer", channel))
    assert world.slack.card("pick-0", channel) is None
    await world.slack.click(channel, "answer", request)
    await until(lambda: world.slack.said("every question"))
    chosen = {
        "choice-0": {"choice": {"selected_option": {"value": "1"}}},
        "choice-1": {"choice": {"selected_options": [{"value": "0"}, {"value": "1"}]}},
    }
    await world.slack.click(channel, "answer", request, state=chosen)
    await until(lambda: world.decisions)
    answers = {"Which colour?": "Green", "Which sizes?": "Blue, Green"}
    assert world.decisions[0].updated_input["answers"] == answers


@pytest.mark.parametrize(("action", "answer"), [("pick-1", "Green, Purple"), ("answer", "Purple")])
async def test_one_question_is_answered_with_one_tap_or_own_words(
    world: World, action: str, answer: str
) -> None:
    world.tools["ask"] = ("AskUserQuestion", {"questions": [QUESTION]}, [])
    channel = await world.open(task="ask")
    _, request = await until(lambda: world.slack.card(action, channel))
    assert world.slack.said("*Green*: b", channel)  # the description, which a button cannot show
    typed = {"other-0": {"other": {"value": "Purple"}}}
    await world.slack.click(channel, action, request, user="U0OTHER", state=typed)
    assert not world.decisions
    await world.slack.click(channel, action, request, state=typed)
    await until(lambda: world.decisions)
    assert world.decisions[0].updated_input["answers"] == {"Which colour?": answer}
    await until(lambda: world.slack.said(f"Your answer: *{answer}*", channel))
    [closed] = [d for d in world.slack.of("chat.update", channel) if "Your answer" in d["text"]]
    assert all(b["type"] == "section" for b in closed["blocks"])


async def test_a_card_notification_says_what_is_asked(world: World) -> None:
    token = "ghp_" + "a" * 36
    # The limit falls inside the token: cut first, its start would no longer look like one.
    command = "echo " + "x" * (cards.NOTICE_LIMIT - 30) + f" {token}"
    world.tools["ask"] = ("AskUserQuestion", {"questions": [QUESTION]}, [])
    world.tools["tool"] = ("Bash", {"command": command}, [])
    channel = await world.open(task="ask")
    _, request = await until(lambda: world.slack.card("pick-0", channel))
    assert world.slack.of("chat.postMessage", channel)[-1]["text"] == f"<@{OWNER}> ❓ Which colour?"
    await world.slack.click(channel, "pick-0", request)
    await until(lambda: world.slack.said("allowed", channel))
    await world.slack.say(channel, "tool")
    await until(lambda: world.slack.card("approve_once", channel))
    text = world.slack.of("chat.postMessage", channel)[-1]["text"]
    assert text.startswith(f"<@{OWNER}> 🔐 Bash: echo xxx") and "[hidden]" in text
    assert "ghp_" not in text


async def test_stop_interrupts_the_turn_and_forgets_the_queue(world: World) -> None:
    world.may_connect.clear()
    channel = await world.open(task="wait")
    await until(lambda: world.connected)
    await world.slack.say(channel, "following")
    await until(lambda: world.slack.said("In line", channel))
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    world.may_connect.set()
    await world.slack.say(channel, "new")
    await until(lambda: "new" in world.prompts)
    assert "following" not in world.prompts


async def test_stop_closes_a_waiting_approval(world: World) -> None:
    world.tools["tool"] = ("Bash", {"command": "make"}, [])
    channel = await world.open(task="tool")
    await until(lambda: world.slack.card("deny", channel))
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped", channel))
    assert world.decisions[0].behavior == "deny"


async def test_only_two_project_sessions_work_at_once_and_main_stays_free(world: World) -> None:
    first = await world.open(task="wait")
    await world.open(task="wait")
    await until(lambda: world.prompts.count("wait") == 2)
    third = await world.open(task="third")
    await until(lambda: world.slack.said("when there is room", third))
    await world.slack.say(world.main, "main")
    await until(lambda: world.slack.said("answer: main", world.main))
    assert "third" not in world.prompts
    await world.slack.command(first, "stop")
    await until(lambda: world.slack.said("answer: third", third))


async def test_a_crashed_session_reports_and_resumes(world: World) -> None:
    channel = await world.open(task="crash")
    await until(lambda: world.slack.said("process died", channel))
    await world.slack.say(channel, "go on")
    await until(lambda: world.slack.said("answer: go on", channel))
    assert [resume for _, resume in world.connected] == [None, "sid-1"]


async def test_a_restart_reconnects_channels_to_their_sessions(world: World) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.stop()
    await world.start()
    await world.slack.say(channel, "go on")
    await until(lambda: "go on" in world.prompts)
    assert world.connected[-1] == (str(world.root / "alpha"), "sid-1")
    assert len(world.slack.of("conversations.create")) == 2


async def test_an_idle_session_drops_its_process_and_resumes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "IDLE_SECONDS", 0.05)
    channel = await world.open()
    await until(lambda: world.disconnected == 1)
    await world.slack.say(channel, "go on")
    await until(lambda: "go on" in world.prompts)
    assert world.connected[-1][1] == "sid-1"


async def test_close_asks_first_then_archives(world: World) -> None:
    channel = await world.open(task="wait")
    await until(lambda: "wait" in world.prompts)
    await world.slack.command(channel, "close")
    _, value = await until(lambda: world.slack.card("close_session"))
    assert not world.slack.of("conversations.archive")
    await world.slack.click(channel, "close_session", value)
    await until(lambda: world.slack.of("conversations.archive", channel))
    assert channel not in {r.channel for r in world.store.open_sessions()}


async def test_main_cannot_be_closed(world: World) -> None:
    await world.slack.command(world.main, "close")
    await until(lambda: world.slack.said("The main session cannot be closed"))


async def test_secrets_are_masked_and_long_answers_become_files(world: World) -> None:
    token = "xoxb-" + "1234567890abc"
    world.texts["secret"] = f"token {token}"
    world.texts["long"] = token + " long " * 3000
    channel = await world.open(task="say secret")
    await until(lambda: world.slack.said("token [hidden]", channel))
    await world.slack.say(channel, "say long")
    [uploaded] = await until(lambda: world.slack.of("upload"))
    assert token not in uploaded["content"] and not world.slack.said(token)


async def test_a_taken_channel_name_gets_a_number(world: World) -> None:
    await world.open(task="same")
    await world.open(task="same")
    assert world.slack.of("conversations.create")[-1]["name"] == "cc-alpha-same-2"


async def test_sessions_work_without_asking_and_deny_reading_the_tokens(world: World) -> None:
    await world.open()
    await world.slack.say(world.main, "hello")
    await until(lambda: len(world.options) == 2)
    for option in world.options:
        settings = json.loads(str(option.settings))
        assert option.permission_mode == "bypassPermissions"
        assert "permissions" not in settings
        assert settings["sandbox"]["enabled"] is True
        assert settings["sandbox"]["filesystem"]["denyRead"][0] == str(config.SECRETS.parent)
        assert any(r.startswith("Read(//") for r in option.disallowed_tools)
        assert option.setting_sources is None  # the owner's guard hooks load


async def test_a_message_with_several_images_does_not_end_the_session(world: World) -> None:
    await world.open()
    await until(lambda: world.options)
    limit = world.options[-1].max_buffer_size
    assert limit is not None  # the SDK's own limit of 1 MB is less than one image can take
    assert limit >= 32 * 1024 * 1024


async def test_stop_while_connecting_never_sends_the_prompt(world: World) -> None:
    world.may_connect.clear()
    channel = await world.open(task="dangerous")
    await until(lambda: world.connected)
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))
    world.may_connect.set()
    await world.slack.say(channel, "later")
    await until(lambda: world.prompts)
    assert world.prompts == ["later"]


async def test_stop_while_waiting_for_a_slot_is_confirmed(world: World) -> None:
    first = await world.open(task="wait")
    await world.open(task="wait")
    await until(lambda: world.prompts.count("wait") == 2)
    third = await world.open(task="third")
    await until(lambda: world.slack.said("when there is room", third))
    await world.slack.command(third, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", third))
    await world.slack.command(world.main, "status")
    await until(lambda: world.slack.said(f"<#{third}> 💤 idle"))
    await world.slack.command(first, "stop")
    await world.slack.say(third, "new")
    await until(lambda: "new" in world.prompts)
    assert "third" not in world.prompts


async def test_stop_during_the_attachment_upload_leaves_no_live_card(world: World) -> None:
    world.slack.may_upload.clear()
    world.tools["tool"] = ("Bash", {"command": "x" * 5000}, [])
    channel = await world.open(task="tool")
    await until(lambda: world.slack.of("files.getUploadURLExternal"))
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopping"))
    world.slack.may_upload.set()
    await until(lambda: world.decisions)
    assert world.decisions[0].behavior == "deny"


async def test_stop_while_a_background_agent_runs_is_not_called_done(world: World) -> None:
    channel = await world.open(task="background")
    await until(lambda: world.slack.said("answer: background", channel))
    await world.slack.command(channel, "stop")
    await until(lambda: world.slack.said("⏹️ Stopped.", channel))


async def test_an_answer_slack_refuses_is_attached_and_the_turn_goes_on(world: World) -> None:
    world.slack.bad_blocks = {"markdown"}
    await world.slack.say(world.main, "hello")
    await until(lambda: world.slack.said("✅ Done", world.main))
    assert world.slack.of("upload")[0]["content"] == "answer: hello"
    assert not world.slack.said("The session failed")


async def test_a_prompt_runs_even_when_slack_refuses_every_post(world: World) -> None:
    world.slack.fail["chat.postMessage"] = "internal_error"
    await world.slack.say(world.main, "one")
    await world.slack.say(world.main, "two")
    await until(lambda: world.prompts == ["one", "two"])


async def test_a_lost_transcript_starts_fresh_and_says_so(world: World) -> None:
    channel = await world.open()
    await until(lambda: world.slack.said("✅ Done", channel))
    await world.stop()
    world.lost.add("sid-1")
    await world.start()
    await world.slack.say(channel, "go on")
    await until(lambda: "go on" in world.prompts)
    assert world.connected[-1][1] is None
    assert world.slack.said("old conversation of this session was not found", channel)
