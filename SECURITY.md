# Security

## Report a vulnerability
Use **Security → Report a vulnerability** on this repository's GitHub page. Please do not open a public
issue, and never send a token. Only the latest version gets fixes.

If a token leaked: revoke it at <https://api.slack.com/apps> (**OAuth & Permissions** → **Revoke
tokens**, **Basic Information** → **App-Level Tokens**), or delete the app. Revoke an API key in the
Claude Console.

## What this program is
It lets one Slack user drive Claude Code on one computer, with the rights of the Linux user it runs
as. It is remote control of that computer by design. Do not run it on a computer, or as a user, whose
files you would not trust to your Slack account.

## Who is trusted
| | |
| --- | --- |
| The owner (`SLACK_OWNER_USER_ID`) | Fully. **Whoever controls that Slack account controls the computer** as far as the settings below allow. Use two-factor authentication. |
| Admins of your Slack workspace, and Slack | They may be able to read or export the channels, install apps, or take over an account. Use a workspace you control. |
| Other members of the workspace | Not at all. Their messages, commands, clicks and reactions are ignored and logged. |
| Text Claude reads (web pages, issues, files, quoted messages) | Not at all, but Claude can be misled by it: *prompt injection*. The limits below are for this. |
| Projects you open | Like in the terminal: a project's own hooks, MCP servers and settings run with your rights. Open only projects you trust. |
| Other programs of the same Linux user | They can read the settings file. There is no protection against them. |

## What protects you by default
- **Claude asks.** Sessions start in Claude Code's normal mode. What your Claude Code settings allow
  already runs without a card; all else that needs a permission waits for your click. A click
  counts only from the owner. The card shows the whole command, or attaches it as a file.
- **Commands run in Claude Code's sandbox** (bubblewrap), and not at all if it cannot start. The
  folder with the Slack tokens is not readable there. Claude can ask to run a command outside
  the sandbox. The card says so, and it is asked each time, also when a rule allows the command.
  Commands you list yourself in Claude Code's `sandbox.excludedCommands` always run outside it.
  **Such a command can read the tokens and change this program: allow it only if you
  understand it.**
- **In the normal mode Claude cannot start work in another session without a card**: opening one, which also
  runs the hooks of that project, or writing to one. In its own session it can plan a later prompt, which
  is shown to you.
- **Bypass mode and `sh` can be turned on only in the settings file**, not from Slack. The owner can still
  choose Claude Code's modes `acceptEdits` and `auto` for a session with `mode`; they ask less.
- The settings file must be private (mode 600), or the program does not start. Tokens are not passed to
  sessions, with one exception, the API key below.
- Text that looks like a token is masked before it is posted. This is a safety net, not a guarantee.
- Opened and closed sessions, decisions on cards, `sh`, `get`, `send_file` and `slack_api` are recorded in
  the table `audit` of `~/.local/state/saccadi/bridge.db`.

## What to know about single features
- <a id="permissionsbypass"></a>**`PERMISSIONS=bypass`** — Claude runs commands and edits files, also
  outside the sandbox, without asking. Then only your own hooks and deny rules stop it; they
  prevent accidents, not a determined attack. One misleading web page can be enough to lose data or
  secrets. Use it only on a computer or a user account made for this.
- **`SHELL_COMMAND=on`** — `sh` runs what the owner types at once, with no sandbox, hook or question.
- **`get`** — the owner can fetch any file this Linux user can read, except the settings folder. So can
  anyone who takes over the owner's Slack account.
- **`send_file`** — Claude can send files of the session's folder to its channel without a card, also a
  `.env` in it; your `Read` deny rules do not cover this tool. The folder of `#cc-main` is all of
  `PROJECTS_ROOT`. For a file elsewhere it asks, but a command you allowed may have copied one
  into the folder. The settings folder is refused.
- **`slack_api`** — in `#cc-main` Claude can call any Slack method the bot has a scope for. In the normal
  mode each call needs your click. Revoking the token and uninstalling the app are refused.
- **`ANTHROPIC_API_KEY`** — Claude Code needs it in its environment, so the commands Claude runs can read
  it as well. Use a key of its own with a spending limit.
- **`SLACK_USER_TOKEN`** — may read and change all your to-dos. The tools show Claude only what
  sessions put there.
- **The Merge button** — merges a pull request with the GitHub login of `gh` on this computer. Only the owner's
  click does it, after a question, for the commit and the target branch the card shows, and only when GitHub calls the pull
  request clean and every check passed; all of this is read again at the click. Cards appear
  only for the repository a project's `origin` names, never for a pull request from a fork. A merge may start a deployment, as anywhere else.
- **Reports** — a session tells `#cc-main` how its work ended only if `#cc-main` asked. The report is marked as
  information whose end the session cannot forge, but Claude can be misled by it like by any text. Sessions
  can wake `#cc-main` only a limited number of times until you write again.
- **“Always allow”** saves a rule in the project, and it then also holds in the terminal.
- **Send to Claude** marks the message as a quote whose end its writer cannot forge, removes invisible
  characters and tells you when an app may show you another text than Claude gets. Claude can
  still be misled by it: look at what you send.
- **Two sessions** can work in one project and see each other's files. A session is not a wall between
  projects either: files outside its folder are readable for Claude after a card, or in the sandbox.

## What is not protected
A compromised Slack account or computer, a malicious dependency or project, and mistakes of Claude
that you allowed. Dependencies are pinned in `uv.lock` for development; `uv tool install` pins only the
direct ones.
