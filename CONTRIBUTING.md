# Contributing

Thank you for looking in here. Issues and pull requests are welcome, small ones too. For a larger change,
open an issue first. Report security problems as [SECURITY.md](SECURITY.md) says, not in an issue.

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src && uv run pytest
```

The tests need no Slack workspace, no login and no secret: they talk to a local server that stands in
for Slack, and to a stand-in for Claude Code. The live tests use the real Claude Code with your own
login and your plan's quota: `uv run pytest -m live`.

- A change of behaviour comes with a test that fails without it.
- Never put real tokens, Slack ids, names, mail addresses or paths of your computer in code, tests,
  issues or pictures. Invent them.
- Keep it for one owner on one computer, with safe defaults: what lets Claude or Slack do more is off until
  the owner turns it on in the settings file.
- New dependencies need a reason.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/). Add a line to
  [CHANGELOG.md](CHANGELOG.md) for what a user notices.
- By contributing you agree that your work is under the [MIT licence](LICENSE).

## Where things are
| | |
| --- | --- |
| `app.py` | start, settings, Slack events |
| `bridge.py` `session.py` | all sessions and their channels; one session and its turns |
| `commands.py` `tools.py` | what the owner can write; what Claude can call |
| `approvals.py` `cards.py` `home.py` | permissions and questions; how messages look |
| `reports.py` `pulls.py` | news for the main session; the cards of pull requests |
| `setup.py` | `saccadi setup` and `check` |
| `chat.py` `store.py` `config.py` | the Slack API; the database; the settings |

## Texts and languages
Write a text in English inside `t("…")`, with `{names}` for values. The English text is the key of the
catalogue in `tr.py`; a test fails if a translation is missing or uses other names. For
another language, add a catalogue like `tr.py` and list it in `CATALOGUES` in `i18n.py`.
