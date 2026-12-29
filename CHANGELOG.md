# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the versions follow
[Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-29

First public version.

- One private Slack channel for each Claude Code session, and `#cc-main`, which can open sessions.
- Permissions, questions and plans as cards; files, voice messages, shortcuts, planned prompts.
- Claude asks before it acts, commands run in a sandbox, and `sh` is off, unless the settings file says
  otherwise.
- `saccadi setup` asks for the settings and installs the service; `saccadi check` says what is missing.
- A card for each pull request Claude opens, with its checks, a merge button and a way to have it fixed.
- `#cc-main` hears how the work it gave to other sessions ends.
- Uses Claude Code's own login or an Anthropic API key.
- English and Turkish.
