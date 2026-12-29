<p align="center"><img src="docs/logo.svg" width="112" alt=""></p>

<h1 align="center">Saccadi</h1>

<p align="center">Your computer does the work. You keep an eye on it from Slack.</p>

You start a job with [Claude Code](https://code.claude.com/docs/en/overview), and then you have to leave
your desk. Ten minutes later it wants to know if it may run the tests, and nobody is there to say yes.

Saccadi fixes that. It connects the Claude Code on your own computer to your Slack, so the whole
conversation fits in your pocket: you ask for something on the bus, tap **Allow** in a queue, and read
the result over coffee.

![A session channel: a finished task with the buttons Changes and Commit + PR, a running task with its latest steps, and a card that asks to allow a command](docs/example.png)

*The people and the shop are invented; the messages and buttons are the ones Saccadi sends.*

> [!NOTE]
> **Saccadi is unofficial.** It is not affiliated with, endorsed by or supported by Anthropic or Slack.
> Claude and Claude Code are trademarks of Anthropic; Slack is a trademark of Slack Technologies.

## What a day with it looks like

1. **You ask.** In the channel `#cc-main` you write: *“Open a session for web-shop and fix the failing
   test.”* You tap Allow, and a private channel for that job appears.
2. **You watch, or you don't.** One message shows what Claude is doing right now, with a stop button. Had
   another thought? Just write it; Claude reads it while it works.
3. **It asks before it acts.** Commands and edits arrive as cards with **Allow** and **Deny**. Questions
   and plans are cards too.
4. **Your phone buzzes when it matters:** the work is done, something failed, or Claude needs you.
5. **You finish it.** Look at the **Changes**, tap **Commit + PR**, see the checks go green and merge.

You can also send files and voice messages, plan work for later (“every morning at 9 …”), and pick up a
conversation that you began in the terminal.

## How it works

```text
your phone  ⇄  Slack  ⇄  Saccadi on your computer  ⇄  Claude Code  ⇄  your projects
```

Saccadi is a small program that runs in the background on your computer and connects *out* to Slack.

- **There is no server of ours,** no public address and no telemetry. Your projects stay where they are;
  what you write and what Claude answers goes through Slack and Anthropic, as it does when you use them.
- **It asks first.** Out of the box, Claude needs your yes for every command and edit that your Claude
  Code settings do not allow already, and its commands run in a sandbox.
- **It obeys one person:** you. Messages and clicks from anybody else are ignored.

> [!WARNING]
> Whoever controls your Slack account can make Claude work on your computer. Please read
> [SECURITY.md](SECURITY.md) before you install this. It is short and honest about the risks.

**Why the name?** A *saccade* is the quick jump your eye makes from one point to the next; you are making
them right now, along this line. *Saccadi* is the Italian plural. A quick look at your phone, a tap, and
back to your day: that is the idea. The logo is that jump.

## What you need

| | |
| --- | --- |
| System | Linux with systemd. **Tested:** Arch-based Linux on x86-64; Ubuntu in CI (tests only, no real session). **Not tested:** other distributions, ARM, WSL. **macOS and Windows:** not tested and not expected to work, because the sandbox setup, the service and the sleep lock are for Linux. |
| Programs | [Claude Code](https://code.claude.com/docs/en/setup), [uv](https://docs.astral.sh/uv/getting-started/installation/), `git`, `bubblewrap`, `socat`; `gh` if Claude should open pull requests |
| Python | 3.14, which uv downloads by itself |
| Slack | a workspace where you may install an app; the free plan is enough |
| Claude | a Claude plan or an Anthropic API key, see [Sign-in](#sign-in) |
| Disk | about 1 GB, and 1.6 GB more after your first voice message |

The small programs are one command away:

```sh
sudo pacman -S git bubblewrap socat        # Arch
sudo apt install git bubblewrap socat      # Debian, Ubuntu
```

Ubuntu 24.04 and later restrict the user namespaces that bubblewrap needs. If sessions fail with a
sandbox error there, follow the AppArmor step in Claude Code's [sandbox
guide](https://code.claude.com/docs/en/sandboxing).

## Setup

`saccadi setup` walks you through this step by step. Before you begin, turn on [two-factor
authentication](https://slack.com/help/articles/204509068) for your Slack account: that account will be
the key to your computer. Then open a terminal on the computer that has your projects:

```sh
uv tool install --python 3.14 git+https://github.com/rakbltvr-lang/saccadi
saccadi setup
```

If the shell does not find `saccadi`, run `uv tool update-shell` and open a new terminal.

`setup` then:

1. gives you a link that creates your own Slack app, with the right permissions already filled in;
2. tells you where to find its two tokens, and asks for them and for your projects folder;
3. tries them with Slack and installs the background service.

A private channel called `#cc-main` appears in your Slack. Say hello there, and you are done.

**Something not working?** `saccadi check` tells you line by line what is missing, and `journalctl --user
-u saccadi -f` shows the log.

**Two nice extras:** `loginctl enable-linger` starts Saccadi with the computer, before you log in. And
[`docs/logo.png`](docs/logo.png) is there if you want the app to have a face in Slack: upload it on the
app's page under **Basic Information** → **Display Information**.

### The Slack app

Prefer to do it by hand, or want to know what `setup` asks for? Here it is:

1. <https://api.slack.com/apps> → **Create New App** → **From a manifest** → your workspace → paste
   [`slack-manifest.json`](src/saccadi/slack-manifest.json) → **Create** → **Install to Workspace**.
2. **OAuth & Permissions**: the **Bot User OAuth Token** (`xoxb-…`).
3. **Basic Information** → **App-Level Tokens** → **Generate** with the scope `connections:write`: a
   token `xapp-…`. One that starts with `xoxe.xapp-` expires after 12 hours: token rotation is on and
   cannot be turned off again. Delete the app and create it once more without rotation.
4. In Slack, your profile → **⋮** → **Copy member ID** (`U…`).

### Settings

They live in `~/.config/saccadi/secrets.env`, a file that only you may read (mode 600). `setup` fills in
the required ones; the others are there when you want them.

| Setting | | Meaning |
| --- | --- | --- |
| `SLACK_BOT_TOKEN` | required | the bot's token |
| `SLACK_APP_TOKEN` | required | the token for the connection to Slack |
| `SLACK_OWNER_USER_ID` | required | the only person it obeys |
| `PROJECTS_ROOT` | required | the folder that holds your projects; each folder in it is one |
| `LANGUAGE` | `en` | `en` or `tr` |
| `PERMISSIONS` | `ask` | `bypass` lets Claude work without asking; read [SECURITY.md](SECURITY.md#permissionsbypass) first |
| `SHELL_COMMAND` | `off` | `on` lets you run commands from Slack with `sh`, without a sandbox |
| `ANTHROPIC_API_KEY` | empty | use this key instead of Claude Code's own login |
| `SLACK_USER_TOKEN` | empty | connects your Slack to-dos, see [To-dos](#to-dos) |

Everything except `SLACK_USER_TOKEN` is read at the start: after a change run `systemctl --user restart
saccadi`. If your hooks or MCP servers need programs in unusual folders, add them to the service's `PATH`
with `systemctl --user edit saccadi`.

## Sign-in

**For your own use, your Claude plan is enough; you do not need an API key.** Saccadi never sees, asks
for or stores a Claude login. It starts Claude Code, unmodified, on your computer, and Claude Code signs
in by itself:

- **Your own Claude plan:** run `claude auth login` once in a terminal on that computer. Nothing else is
  needed. When the login ends, sign in there again; it cannot be done from Slack.
- **An API key:** add `ANTHROPIC_API_KEY=sk-ant-…` to the settings file. Usage is billed to that key.

What Anthropic says about this (read on 2026-12-28; the linked pages are what counts):

- [Legal and compliance](https://code.claude.com/docs/en/legal-and-compliance): a developer may not offer
  Claude.ai login in their product or route requests through plan credentials on behalf of users. People
  may sign in to the unmodified Claude Code with their own plan. The plan's limits assume ordinary,
  individual use.
- [Agent SDK overview](https://code.claude.com/docs/en/agent-sdk/overview): products built on the Agent
  SDK, which Saccadi uses, may not offer claude.ai login unless Anthropic approved it, and should use API
  keys.
- [Agent SDK with your
  plan](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan):
  Agent SDK use draws from the limits of your plan.

In short: run it for yourself, on your own computer, with your own account. Do not offer it to others as
a service on your plan. For anything beyond personal use, or if you are unsure, use an API key.

## Everyday use

Mostly, you just write. A few things worth knowing:

- **Start something.** Write in `#cc-main`: “open a session for web-shop and fix the failing test”. After
  your click on Allow it opens a channel and starts. Or use `/cc new` for a form, `/cc new <project>
  <task>`, or the app's **Home** tab.
- **Talk to a session.** Every message in its channel is a prompt. One sent while Claude works reaches
  the running turn, as in the terminal.
- **Send files or your voice.** Files you attach are saved on the computer and given to Claude. Results
  come back as files. A voice message is turned into text on your computer, shown to you and used as the
  prompt.
- **Decide.** Permissions, questions and plans arrive as cards. “Always allow” saves the rule shown on
  the card in the project's `.claude/settings.local.json`.
- **Get called.** Work longer than a minute, a failure or a question ends with a mention, which reaches
  your phone. If the work changed files, the mention has the buttons **Changes** and **Commit + PR**.
- **Follow a pull request.** When Claude opens one on GitHub in a project's session, a card follows its
  checks and tells you how they end. When all passed and GitHub has no objection, **Merge** is on the
  card; when one failed, **Let Claude fix it**. This needs [`gh`](https://cli.github.com), signed in on
  the computer.
- **Hand over a bigger job.** `#cc-main` can ask a session it opened for a report. It is then woken when
  the work is done, fails or needs a decision, so you can hand it a job in several steps.
- **Use the shortcuts.** **New session** opens the form anywhere. **Send to Claude** (⋮ on any message)
  hands that message to a session, as a quote and not as your instruction.

### Commands

You never have to learn these, but they are quick:

| Write `/cc name`, or `!name` in the channel | |
| --- | --- |
| `new` `status` `stop` `close` | open, list, stop and archive sessions |
| `sessions [project]` `resume <id>` | continue a conversation from the terminal |
| `fork` `terminal` | copy this conversation; the command that opens it in a terminal |
| `rewind` | go back to before one of your messages, with the files Claude edited |
| `tasks` `export` | background jobs; the conversation as a file |
| `model` `effort` `mode` | settings of this session, such as `mode plan` |
| `diff` `get <path>` | changes as a file; a file, a folder's list or the newest matches of `out/*.png` |
| `memory [no]` `permissions` `hooks` `skills` `mcp [name]` | what the terminal shows under these names |
| `sh <command>` | run a command in the session's folder; off by default |
| `schedules` `cancel <no>` | planned prompts |
| `watch on\|off` `pc` | news of sessions in the terminal; disk, memory, GPU and battery |

Any other `!name` is a Claude Code command or skill: `!compact`, `!clear`, `!usage`. Reactions: 🛑 stop, 🔁
repeat the last request, 🚀 commit and open a pull request.

For later work, ask in plain words: “every morning at 9, look at the open issues”. When your plan's limit
interrupts work, the session goes on by itself after the reset.

### To-dos

Sometimes the next step is yours: pay a bill, click something in a dashboard. Claude can put such things
into the **To-dos** of your Slack, marked with 🤖. Slack allows that only with a token of your own: copy
the **User OAuth Token** (`xoxp-…`) from **OAuth & Permissions** and add it as `SLACK_USER_TOKEN`. It may
read and change your to-dos, nothing else.

## Update

```sh
uv tool upgrade saccadi
systemctl --user restart saccadi
```

Read [CHANGELOG.md](CHANGELOG.md) first. If `saccadi check` then says that the app lacks permissions:
**App Manifest** → paste the new [file](src/saccadi/slack-manifest.json) → **Save**, then **Install App**
→ **Reinstall**. The tokens stay the same. A restart ends background jobs; interrupted work goes on by
itself.

## Uninstall

No hard feelings. These commands remove Saccadi with its settings and data:

```sh
systemctl --user disable --now saccadi
rm ~/.config/systemd/user/saccadi.service
uv tool uninstall saccadi
rm -r ~/.config/saccadi ~/.local/state/saccadi   # tokens, database, received files
rm -rf ~/.cache/huggingface/hub/models--*faster-whisper-large-v3-turbo   # the voice model
```

Then delete the app at <https://api.slack.com/apps>, which also ends its tokens, and archive the `cc-`
channels. Your projects and Claude Code's own conversations in `~/.claude` stay.

## Limits

Better to know these before than after:

- One owner, one computer. Teams are not supported.
- Nothing runs while the computer is off, asleep or offline. Slack then tells you after about ten minutes
  if work was running, and your messages are read when it is back. Buttons and reactions from that time
  are lost.
- Work that a crash or a restart interrupted goes on by itself once; after that you are asked.
- Two project sessions work at a time; the others wait.
- After 30 idle minutes a session's process ends; your next message resumes it. Closing a session, a
  restart or a new model, effort or mode ends its background jobs.
- `rewind` restores files that Claude's file tools changed, not the effects of commands.
- `sh` ends a command after two minutes.
- Do not write to one conversation from Slack and a terminal at the same time.
- Your messages and Claude's answers are stored by Slack under your workspace's rules.

## Join in

Found a bug, or have an idea? Open an issue; you are welcome here. [CONTRIBUTING.md](CONTRIBUTING.md)
explains how to run the tests, which need no Slack account and no login.

Licence: [MIT](LICENSE). The Agent SDK it installs contains Claude Code, which has [its own
terms](https://code.claude.com/docs/en/legal-and-compliance).
