"""The card of a pull request, with a stand-in for gh that answers from a file."""

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import World, until

from saccadi import pulls

URL = "https://github.com/acme/web-shop/pull/12"
RAN = {"status": "COMPLETED", "conclusion": "SUCCESS", "name": "test"}
GH = """#!/bin/sh
cd "$(dirname "$0")"
echo "$*" >> calls
case "$1 $2" in
  "pr view") [ "$3" = "$(cat url)" ] && cat pull.json;;
  "repo view") echo '{"mergeCommitAllowed":false,"squashMergeAllowed":true}';;
  "pr merge") [ -e refuse ] && exit 1; sed -i 's/"OPEN"/"MERGED"/' pull.json;;
esac
"""


class GitHub:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir()
        (folder / "gh").write_text(GH)
        (folder / "gh").chmod(0o755)
        (folder / "url").write_text(URL)
        self.pull: dict[str, Any] = {
            "url": URL, "number": 12, "title": "Fix <the> total", "state": "OPEN",
            "isDraft": False, "mergeStateStatus": "CLEAN", "headRefName": "fix/total",
            "baseRefName": "main",
            "isCrossRepository": False,
            "author": {"login": "sam"}, "headRefOid": "a" * 40,
            "updatedAt": datetime.now(UTC).isoformat(), "statusCheckRollup": [RAN],
        }  # fmt: skip
        self.set()

    def set(self, **changes: Any) -> None:
        self.pull |= changes
        draft = self.folder / "draft"
        draft.write_text(json.dumps(self.pull))
        draft.replace(self.folder / "pull.json")  # gh never reads half of it

    def merges(self) -> list[str]:
        calls = (self.folder / "calls").read_text().splitlines()
        return [call for call in calls if call.startswith("pr merge")]


@pytest.fixture
def github(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    found = GitHub(tmp_path / "gh")
    monkeypatch.setenv("PATH", f"{found.folder}:/usr/bin:/bin")
    monkeypatch.setattr(pulls, "LOOK_SECONDS", 0.0)
    monkeypatch.setattr(pulls, "WAIT_SECONDS", 0.01)
    git = ["/usr/bin/git", "-C", str(world.root / "alpha")]
    subprocess.run([*git, "init", "-q"], check=True)  # noqa: S603
    origin = "git@github.com:Acme/web-shop.git"
    subprocess.run([*git, "remote", "add", "origin", origin], check=True)  # noqa: S603
    world.texts["link"] = f"I opened {URL}."
    return found


def newest(world: World, channel: str) -> dict[str, Any]:
    posts = world.slack.of("chat.postMessage", channel) + world.slack.of("chat.update", channel)
    return next((p for p in reversed(posts) if p["text"].startswith("🔀")), {"text": ""})


def card(world: World, channel: str) -> str:
    """What the card says now."""
    return str(newest(world, channel)["text"])


def button(world: World, action: str, channel: str) -> str:
    """The value of a button the card has now."""
    found = [e for b in newest(world, channel).get("blocks", []) for e in b.get("elements", [])]
    return next((e["value"] for e in found if e["action_id"] == action), "")


async def clickable(world: World, action: str, channel: str) -> str:
    """The same, once the bridge has saved the card: no person clicks before that."""

    def value() -> str:
        found, row = button(world, action, channel), world.store.pull(URL)
        return found if found and row and row.shown.startswith(f"{found} ") else ""

    return str(await until(value))


async def test_the_card_follows_the_checks_and_the_owner_merges(
    world: World, github: GitHub
) -> None:
    github.set(statusCheckRollup=[{"status": "IN_PROGRESS", "name": "test"}])
    channel = await world.open(task="say link")
    await until(lambda: "still running: 1 of 1" in card(world, channel))
    assert "Fix &lt;the&gt; total" in card(world, channel)
    assert not button(world, "merge_pull", channel)
    github.set(statusCheckRollup=[RAN])
    await until(lambda: world.slack.said("All checks of PR #12 passed", channel))
    value = await clickable(world, "merge_pull", channel)
    await world.slack.click(channel, "merge_pull", value, user="U0OTHER")
    await asyncio.sleep(0.1)
    assert not github.merges()
    await world.slack.click(channel, "merge_pull", value)
    await until(lambda: "Merged" in card(world, channel))
    assert github.merges() == [f"pr merge {URL} --squash --match-head-commit {'a' * 40}"]


@pytest.mark.parametrize(
    "change",
    [
        {"headRefOid": "b" * 40},
        {"baseRefName": "production"},
        {"statusCheckRollup": [{**RAN, "conclusion": "FAILURE"}]},
        {"statusCheckRollup": [RAN, {"state": "PENDING", "context": "deploy"}]},
        {"statusCheckRollup": []},
        {"mergeStateStatus": "BLOCKED"},
        {"isDraft": True},
        {"state": "CLOSED"},
    ],
)
async def test_an_old_card_merges_nothing_that_has_changed(
    world: World, github: GitHub, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    channel = await world.open(task="say link")
    value = await clickable(world, "merge_pull", channel)
    github.set(**change)
    await world.slack.click(channel, "merge_pull", value)
    await until(lambda: world.slack.said("The pull request has changed", channel))
    assert not github.merges()


async def test_a_ready_card_still_follows_what_changes(world: World, github: GitHub) -> None:
    channel = await world.open(task="say link")
    await until(lambda: button(world, "merge_pull", channel))
    assert "sam · acme/web-shop" in card(world, channel)
    github.set(baseRefName="production")
    await until(lambda: "→ `production`" in card(world, channel))


async def test_a_merge_state_github_has_not_worked_out_is_no_objection(
    world: World, github: GitHub
) -> None:
    github.set(mergeStateStatus="UNKNOWN")
    channel = await world.open(task="say link")
    await until(lambda: "Checks passed: 1" in card(world, channel))
    assert "does not allow" not in card(world, channel)
    github.set(mergeStateStatus="CLEAN")
    await until(lambda: button(world, "merge_pull", channel))


async def test_a_card_slack_refused_is_tried_again(world: World, github: GitHub) -> None:
    channel = await world.open(task="hello")
    await until(lambda: world.slack.said("✅ Done", channel))
    world.slack.fail["chat.postMessage"] = "internal_error"
    await world.slack.say(channel, "say link")
    await until(lambda: (github.folder / "calls").exists())
    await asyncio.sleep(0.1)
    del world.slack.fail["chat.postMessage"]
    await until(lambda: "Checks passed: 1" in card(world, channel))


async def test_a_refused_merge_is_told(world: World, github: GitHub) -> None:
    (github.folder / "refuse").touch()
    channel = await world.open(task="say link")
    value = await clickable(world, "merge_pull", channel)
    await world.slack.click(channel, "merge_pull", value)
    await until(lambda: world.slack.said("GitHub has not merged it", channel))


async def test_failed_checks_can_be_given_back_to_claude_once(world: World, github: GitHub) -> None:
    failed = {"status": "COMPLETED", "conclusion": "FAILURE", "name": "lint `x` <!channel>"}
    github.set(statusCheckRollup=[RAN, failed])
    channel = await world.open(task="say link")
    value = await clickable(world, "fix_pull", channel)
    assert "<!channel>" not in card(world, channel)
    for _ in range(2):
        await world.slack.click(channel, "fix_pull", value)
    await until(lambda: world.slack.said("already asked to fix", channel))
    asked = [p for p in world.prompts if "The checks of your pull request" in p]
    assert len(asked) == 1 and URL in asked[0] and "lint" not in asked[0]


@pytest.mark.parametrize(
    ("said", "change"),
    [
        (URL.replace("web-shop", "other"), {}),
        (URL.replace("acme", "evil"), {}),
        (URL, {"state": "MERGED"}),
        (URL, {"isCrossRepository": True}),
        (URL, {"updatedAt": (datetime.now(UTC) - timedelta(days=1)).isoformat()}),
    ],
)
async def test_only_a_new_open_one_of_the_project_gets_a_card(
    world: World, github: GitHub, said: str, change: dict[str, Any]
) -> None:
    (github.folder / "url").write_text(said)
    github.set(**change)
    world.texts["link"] = f"See {said}"
    channel = await world.open(task="say link")
    await until(lambda: world.slack.said("✅ Done", channel))
    await asyncio.sleep(0.2)
    assert not card(world, channel)


async def test_a_restart_goes_on_with_the_same_card(world: World, github: GitHub) -> None:
    github.set(statusCheckRollup=[{"status": "QUEUED", "name": "test"}])
    channel = await world.open(task="say link")
    await until(lambda: "still running" in card(world, channel))
    await until(lambda: (row := world.store.pull(URL)) and row.ts)  # saved as well
    await world.stop()
    github.set(statusCheckRollup=[RAN])
    await world.start()
    await until(lambda: "Checks passed: 1" in card(world, channel))
    posts = [p for p in world.slack.of("chat.postMessage", channel) if p["text"].startswith("🔀")]
    assert len(posts) == 1


async def test_no_checks_are_not_taken_for_passed_ones(
    world: World, github: GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.set(statusCheckRollup=[])
    channel = await world.open(task="say link")
    await until(lambda: "Waiting for the checks" in card(world, channel))
    monkeypatch.setattr(pulls, "REGISTER_SECONDS", 0.0)
    await until(lambda: "No checks ran" in card(world, channel))
    assert not button(world, "merge_pull", channel)


async def test_a_card_belongs_to_its_channel(world: World, github: GitHub) -> None:
    channel = await world.open(task="say link")
    value = await clickable(world, "merge_pull", channel)
    other = await world.open("beta", "hello")
    await world.slack.click(other, "merge_pull", value)
    await until(lambda: world.slack.said("no longer valid", other))
    assert not github.merges()
