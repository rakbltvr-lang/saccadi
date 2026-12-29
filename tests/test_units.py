"""Rules that need no Slack: settings, redaction and answer reading."""

import time
from pathlib import Path
from typing import Any

import pytest

from saccadi import cards, config

GOOD = "SLACK_BOT_TOKEN=xoxb-1\nSLACK_APP_TOKEN='xapp-1'\nSLACK_OWNER_USER_ID=U1\n"


def write(path: Path, text: str, mode: int = 0o600) -> Path:
    file = path / "secrets.env"
    file.write_text(text + f"PROJECTS_ROOT={path}\n")
    file.chmod(mode)
    return file


def test_settings_load_from_a_private_file(tmp_path: Path) -> None:
    loaded = config.load(write(tmp_path, GOOD))
    assert (loaded.app_token, loaded.owner, loaded.projects_root) == ("xapp-1", "U1", tmp_path)


@pytest.mark.parametrize(
    ("text", "mode", "problem"),
    [
        (GOOD, 0o644, "chmod 600"),
        (GOOD.replace("xoxb-1", ""), 0o600, "SLACK_BOT_TOKEN"),
        (GOOD.replace("xapp-1", "xoxb-2"), 0o600, "SLACK_APP_TOKEN"),
        (GOOD.replace("xapp-1", "xoxe.xapp-1"), 0o600, "expires after 12 hours"),
        (GOOD + "PERMISSIONS=yes\n", 0o600, "PERMISSIONS in .* must be ask or bypass"),
        (GOOD + "LANGUAGE=de\n", 0o600, "LANGUAGE in .* must be en or tr"),
    ],
)
def test_bad_settings_say_what_to_fix(tmp_path: Path, text: str, mode: int, problem: str) -> None:
    with pytest.raises(config.ConfigError, match=problem):
        config.load(write(tmp_path, text, mode))


def test_the_defaults_are_the_safe_ones(tmp_path: Path) -> None:
    loaded = config.load(write(tmp_path, GOOD))
    chosen = (loaded.language, loaded.bypass, loaded.shell_command, loaded.api_key)
    assert chosen == ("en", False, False, "")


def test_the_projects_folder_has_to_be_named(tmp_path: Path) -> None:
    file = write(tmp_path, GOOD)
    file.write_text(GOOD)
    with pytest.raises(config.ConfigError, match="PROJECTS_ROOT is missing"):
        config.load(file)


def test_missing_settings_point_to_the_setup(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError, match="saccadi setup"):
        config.load(tmp_path / "none.env")


@pytest.mark.parametrize(
    "secret",
    [
        "xapp-1-A0-123456",
        "sk-ant-" + "a" * 30,
        "ghp_" + "a" * 36,
        "AKIA" + "A" * 16,
        "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
    ],
)
def test_token_shapes_are_masked_in_nested_blocks(secret: str) -> None:
    assert cards.redact([{"text": f"a {secret} b"}]) == [{"text": "a [hidden] b"}]


def test_several_choices_and_own_text_are_joined() -> None:
    asked: list[dict[str, Any]] = [
        {"question": "Q", "multiSelect": True, "options": [{"label": "A"}, {"label": "B"}]},
        {"question": "R", "options": [{"label": "A"}]},
    ]
    values = {
        "choice-0": {"choice": {"selected_options": [{"value": "0"}, {"value": "1"}]}},
        "other-0": {"other": {"value": "C"}},
        "choice-1": {"choice": {"selected_option": {"value": "0"}}},
        "other-1": {"other": {"value": "D"}},
    }
    assert cards.read_answers(asked, values) == {"Q": "A, B, C", "R": "D"}


def test_an_unusual_bash_option_is_shown_for_approval() -> None:
    shown = cards.tool_detail("Bash", {"command": "ls", "dangerouslyDisableSandbox": True})
    assert "dangerouslyDisableSandbox: true" in shown


@pytest.mark.parametrize(
    "command",
    [
        'echo "-----BEGIN PRIVATE KEY-----"; touch SECOND_COMMAND',
        "rm -r task-queue-production-SECOND_COMMAND",
    ],
)
def test_masking_never_hides_the_rest_of_a_command(command: str) -> None:
    assert "SECOND_COMMAND" in cards.redact(command)


def test_a_whole_private_key_is_masked_with_its_short_last_line() -> None:
    body = "\n".join(["A" * 64, "B" * 64, "Cc=="])
    key = f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----"
    assert cards.redact(f"a {key} b") == "a [hidden] b"


def test_a_long_reason_cannot_push_out_the_warnings() -> None:
    blocks = cards.approval("r", "U1", "Bash", "x" * 5000, "y" * 5000, "Bash(make:*)")
    assert "the attached file has all of it" in str(blocks) and "Bash(make:*)" in str(blocks)


def test_flags_come_before_a_long_command() -> None:
    data = {"command": "x" * 5000, "dangerouslyDisableSandbox": True}
    assert cards.tool_detail("Bash", data).startswith("dangerouslyDisableSandbox: true")


def test_a_plan_shows_everything_that_is_approved_with_it() -> None:
    data = {"plan": "step 1", "allowedPrompts": [{"tool": "Bash", "prompt": "run tests"}]}
    assert "run tests" in cards.tool_detail("ExitPlanMode", data)


def test_masking_stays_fast_on_hostile_whitespace() -> None:
    started = time.perf_counter()
    cards.redact("-----BEGIN PRIVATE KEY-----" + " " * 16_000)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("before", ["a\\n", "a\\r\\n", "key%3D", "key="])
def test_a_token_after_an_escape_is_masked(before: str) -> None:
    assert cards.redact(before + "ghp_" + "a" * 36) == before + "[hidden]"


def test_a_long_description_cannot_push_out_the_command() -> None:
    data = {"description": "y" * 3000, "command": "x" * 5000, "dangerouslyDisableSandbox": True}
    shown = cards.tool_detail("Bash", data)
    assert shown.startswith("dangerouslyDisableSandbox: true\ncommand: x")


def test_a_notice_is_masked_before_it_is_cut_and_escaped_after() -> None:
    assert cards.brief("a\n b") == "a b"
    cut = cards.brief("x" * (cards.NOTICE_LIMIT - 10) + " ghp_" + "a" * 36)
    assert "ghp_" not in cut
    assert cards.brief("&" * 500) == "&amp;" * (cards.NOTICE_LIMIT - 1) + "…"


@pytest.mark.parametrize(
    ("answer", "line"),
    [
        ("\n## **Done**\nlater", "Done"),
        ("- **`a_b.py` is fixed**, [PR](https://x.dev/1) open", "a_b.py is fixed, PR open"),
        ("---\n```sh\nmake all\n```", "make all"),
        ("> _not_: 2 * 3 * 4 and snake_case_name", "not: 2 * 3 * 4 and snake_case_name"),
        ("***\n", ""),
    ],
)
def test_the_first_line_of_an_answer_has_no_markdown_marks(answer: str, line: str) -> None:
    assert cards.first_line(answer) == line


def test_many_options_fit_slacks_limits() -> None:
    options = [{"label": f"{n} " + "x" * 100, "description": "d"} for n in range(30)]
    blocks = cards.questions("r", "U1", [{"question": "Q", "options": options}])
    rows = [b["elements"] for b in blocks if b["type"] == "actions"]
    picks = [e for row in rows for e in row if e["action_id"].startswith("pick-")]
    assert len(picks) == 30 and all(len(row) <= 25 for row in rows)
    assert all(len(e["text"]["text"]) <= 75 for e in picks)
