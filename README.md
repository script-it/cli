# <img src="assets/logo.png" alt="" height="30" align="top"> Script.it

[![PyPI](https://img.shields.io/pypi/v/scriptit-cli.svg)](https://pypi.org/project/scriptit-cli/)
[![Python](https://img.shields.io/pypi/pyversions/scriptit-cli.svg)](https://pypi.org/project/scriptit-cli/)
[![CI](https://github.com/script-it/cli/actions/workflows/ci.yml/badge.svg)](https://github.com/script-it/cli/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

<img src="assets/squiggle.png" alt="" width="100%">

Your [Script.it](https://script.it) workspace, from the terminal — and from any
coding agent.

Script.it turns a knowledge-work task into a script you can read, edit and
depend on: describe what you want, connect the apps it needs, then run it on
demand, on a schedule, or from a webhook. Your scripts run in an isolated cloud
environment with your integrations already connected.

This CLI drives that environment from your machine.

## Using this with a coding agent?

Give the agent the bundled [Script.it skill](agent-skills/scriptit/SKILL.md)
first. It tells the agent how to authenticate, create a session, fetch its live
instructions, and use every client-side command without copying product rules
that can go stale.

Install the CLI and skill using the steps below, then tell the agent: **Use
Script.it.**

## Install

**Before you start.** Python 3.9 or newer, and a Script.it account — create one
at [script.it](https://script.it), or point the CLI at a self-hosted deployment
with `--api-url`.

**1. Install the CLI.** It goes in its own isolated environment, so its
dependencies never mix with a project's. Install the released package from
PyPI, or the latest `main` straight from this repository:

```bash
# released package, from PyPI
uv tool install scriptit-cli

# latest main, from GitHub
uv tool install git+https://github.com/script-it/cli.git
```

<details>
<summary>Other installers</summary>

```bash
# pipx — same isolation as uv tool
pipx install scriptit-cli
pipx install git+https://github.com/script-it/cli.git

# plain pip, into whatever environment is active
pip install scriptit-cli
pip install git+https://github.com/script-it/cli.git
```

Prefer `uv tool` or `pipx`: they keep the CLI and its dependencies out of
whatever environment happens to be active.

No `uv`? `curl -LsSf https://astral.sh/uv/install.sh | sh`, or use `pipx`.
</details>

**2. Check it landed.**

```bash
scriptit version
```

**3. Sign in.** This opens your browser on an approval page: check it shows the
same short code the CLI printed, approve, and the CLI finishes on its own. Your
password never reaches the CLI — it stores a refresh token, plus the
short-lived token it trades that for, at `~/.config/scriptit/credentials.json`
(mode 0600):

```bash
scriptit auth login
```

The browser never has to reach the machine the CLI runs on, so the same
command works over SSH, in a container or in a hosted agent's terminal: where
no window can open, open the printed link wherever you're signed in. The link
carries nothing anyone else can sign in with, so it is safe to pass through a
chat, and if the command is interrupted before you approve, running it again
resumes the same link. When a coding agent runs this, the CLI prints the URL
instead of opening a window — the agent's browser is not the one that would
have opened. `--no-browser` forces that anywhere. For an on-prem deployment,
add `--api-url https://<your-deployment>` — the CLI reads the auth mode from it
and switches to a device-code flow by itself.

**4. See what you have, then run one.** `skills list` is the index of your
scripts (alongside the platform's own skills); `start` takes a bare name from
it and resolves it across your workspaces:

```bash
scriptit skills list
scriptit start <name-from-that-list>
```

**5. Set up your coding agent.**

Install the entry-point skill once, and any agent that reads skills knows how
to drive your workspace.

In Claude Code, install it as a plugin — this repository is its marketplace:

```
/plugin marketplace add script-it/cli
/plugin install scriptit@script-it
```

`claude plugin update scriptit@script-it` brings it up to date, or turn on
auto-update for the `script-it` marketplace under `/plugin`. The plugin also
connects Script.it's MCP server (`https://api.script.it/mcp`); sign in to it
from `/mcp`.

Codex installs the same plugin from the same marketplace:

```bash
codex plugin marketplace add script-it/cli
codex plugin add scriptit@script-it
```

Any other host that reads skills from a folder takes the file directly:

```bash
mkdir -p ~/.claude/skills/scriptit
curl -sSL https://raw.githubusercontent.com/script-it/cli/main/agent-skills/scriptit/SKILL.md \
  -o ~/.claude/skills/scriptit/SKILL.md
```

A host that reads only an `AGENTS.md` takes the file's contents pasted there.
[Use it from a coding agent](#use-it-from-a-coding-agent) explains what the
skill does and why it stays this small.

### Keeping it current, and removing it

```bash
uv tool upgrade scriptit-cli
uv tool uninstall scriptit-cli
```

`uv tool upgrade` follows the source you installed from: the latest release
for the PyPI package, the latest `main` for a git install. Running
`uv tool install` with the other source switches between them.

Logging out forgets the stored credential without uninstalling anything:

```bash
scriptit auth logout
```

## Why you might want it

- **Work on your automations with a coding agent.** Point Claude Code, Codex or
  Cursor at your Script.it workspace and let it read, write and run your
  scripts. That is what this CLI was built for — see
  [Use it from a coding agent](#use-it-from-a-coding-agent).
- **Stay in the terminal.** Run a script, tail its logs, check a trigger, move a
  file, without switching to the browser.
- **Let an agent show you its work, not just describe it.**
  `scriptit auth browser-url --next <path>` prints a one-time link that opens
  straight to a script or run in the app, already signed in. An agent with a
  browser you can see opens it there itself — so when it finishes something you
  watch the block tree and its outputs come up instead of reading a paragraph
  about them. The link lends this machine's login, lives 60 seconds and works
  once; you get an email whenever one is used from somewhere new.
- **Script your scripts.** The commands this client answers speak `--json`, so
  you can wire Script.it into whatever you already automate with.

## How it works

The CLI is a thin remote client. Commands you type run **in your Script.it
environment**, not on your machine:

```
scriptit (your machine)
  │  Bearer <token>                     (scriptit auth login)
  ▼
Script.it  ──►  your isolated environment  ──►  your script, your integrations
```

Nothing automation-related runs locally. No scripts execute on your machine, and
your integration credentials are never copied to it. Everything you run lands in
a real session you can watch live in the Script.it app — the same view your
teammates see.

## Connect

[Install](#install) covers signing in. Beyond that, keep several accounts or
deployments side by side as named profiles:

```bash
scriptit auth login --api-url https://scriptit.internal.example --profile work
scriptit auth use work
scriptit auth status
```

## Use

```bash
scriptit start weekly-report          # run a script
scriptit logs <run-id>                # ...and read what it did
scriptit trigger list                 # what fires it, and when
scriptit integrations list            # what it can reach
scriptit describe --concepts          # the full platform reference
scriptit describe --system            # agent-ready runtime context
```

Run any shell command in your environment:

```bash
scriptit exec -- ls /workspaces
scriptit exec --timeout 300 -- pytest -q
scriptit exec --cwd /workspaces/<workspace-id> -- ls
```

`--timeout` is enforced **where the command runs**, so it exits `124` there
rather than outliving a client that stopped waiting.

Move files both ways:

```bash
scriptit exec -- ls /workspaces/<workspace-id>
scriptit fs push ./report.csv /workspaces/<workspace-id>/assets/report.csv
scriptit fs pull /workspaces/<workspace-id>/logs/run.log .
scriptit fs read data_files/report/output.html
```

A relative remote path starts where `exec` runs, in the session's directory,
so a path that works in `exec` names the same file in `fs`.

### Sessions

Every command runs inside a **session** — the same kind of conversation the
in-app agent works in, and you can watch it live in the app. A session is
sticky: it persists across commands and across shells until you start another.

```bash
scriptit session current              # which session am I on, and why
scriptit session new                  # start a fresh one
scriptit context                      # fetch this session's agent instructions
scriptit session use ses_abc123       # reattach to an earlier one
scriptit session list                 # recent sessions
```

The session has its own directory, and that directory is the working directory
for every command you run. Your workspaces are mounted inside it, so a script at
`/workspaces/<wid>/my-script` is also `workspaces/<wid>/my-script` from where
commands land. It is a mount, not a copy — anything you change is immediately
visible in the app and to every other session. `data_files/` is the session's
own scratch space.

To run one command in a different session without disturbing the sticky one:

```bash
SCRIPTIT_SESSION=ses_abc123 scriptit exec -- ls
```

That is also how an agent harness gives each task its own transcript.

### Workspace and organization sessions

A shared workspace and the organization itself each have their own sessions,
sandbox, triggers and connections, which belong to the workspace or the
organization rather than to one person: the app's workspace sessions and
organization sessions, which its Switch account menu works as. Name one before
the command to work there with your own login:

```bash
scriptit --workspace Support session new                # a shared workspace's, by name or id
scriptit --workspace Support exec -- ls
scriptit --organization-sessions trigger list           # your selected organization's
scriptit --organization-sessions=Acme session list      # another organization's, by name or id
```

An organization is named only after `=`: the word after a bare
`--organization-sessions` is always the command. `SCRIPTIT_WORKSPACE` and
`SCRIPTIT_ORGANIZATION_SESSIONS` name one for every command of a process
instead; in the latter, `1` is your selected organization's sessions and any
other value an organization's name or id.

A workspace name is looked up in the organization selected in the app first,
then in your other organizations. Each place keeps its own current session,
separate from your own. What you may do there is what the app allows: a
workspace's editors work in its sessions, and its readers can only watch them
when the workspace lets them. A place's first session starts it, so commands
that start no session (`fs`, `session list`) answer that it has no sessions yet
until one does. `scriptit --workspace Support auth status` shows where commands
would run.

### Machine-readable output

Add `--json` to any of `auth`, `context`, `fs`, `session`, `sandbox` or
`version`.
**stdout becomes exactly one JSON document, and everything else — progress,
prompts, warnings, errors — goes to stderr**, so you can pipe stdout straight
into a parser:

```bash
scriptit sandbox status --json | jq -r '.sandboxes[].state'
scriptit context --json | jq -r '.skills'
```

On failure the document is the error object Script.it's own CLI reports, and
the exit code is non-zero — including when the argument parser is the thing that
rejected the command, so there is no case where stdout comes back empty:

```json
{"error": {"type": "api_error", "message": "read failed (403): ...", "status_code": 403}}
```

`type` names the class of error, for a caller to branch on: `invalid_argument`,
`not_connected`, `auth_failed`, `api_error` (Script.it refused the request, with
its `status_code` and its `code` when it has one), `transport_error`,
`session_not_found`, `file_not_found`, `file_error`. `message` is for a person.
A forwarded command or `exec` that this client ends itself — not connected, a
refused request, an interrupt — writes the same object as its last stderr line,
where Script.it's CLI writes its own.

`auth login --json` still opens a browser and prints its progress, but to
stderr; the document it returns is the resulting login. `fs read` is the one
exception: it writes the file's bytes unmodified, so `--json` is accepted and
ignored rather than promising a document it will not produce. `exec` likewise
streams the command's own output. Forwarded commands pass `--json` through to
Script.it, which decides what it means.

### Which commands are which

This client answers `auth`, `context`, `exec`, `fs`, `session`, `sandbox` and
`version` itself. **Everything else is forwarded** — `start`, `status`, `logs`,
`wait`, `validate`, `describe`, `trigger *`, `integrations *`, `skills *`, … —
and answered by Script.it.

That is deliberate: the platform stays the single source of behavior, so a
feature added there works through the client you already have. No upgrade
needed, and no command list here to fall out of date.

`scriptit --help` covers the local commands; `scriptit describe --concepts`
covers the structured platform reference, and `scriptit describe --system`
renders that runtime knowledge for agent context.

## Use it from a coding agent

One file — [`agent-skills/scriptit/`](agent-skills/scriptit/SKILL.md) — installed
into the agent host once, as the Claude Code or Codex plugin or as a plain
skill file;
[Set up your coding agent](#set-up-your-coding-agent) above has the commands.

The skill carries almost no platform knowledge on purpose. It creates a fresh
session, then runs `scriptit context` to fetch one complete live bundle of
runtime guidance, product behavior, external-agent workflow, authoritative app
links, connected integrations, and current skills. The workstation client only
transports and prints that bundle, so agent behavior is updated with the
platform instead of being copied into each CLI release.

## Good to know

- **Sessions run one command at a time.** A second command queues rather than
  interleaving; the client waits for you.
- **Paused environments wake automatically.** Any command resumes yours and
  waits until it is ready, so there is nothing to start by hand.
- **V2 output is read in full, in pages.** Commands stay readable in the app,
  and their actual exit codes reach your terminal. The saved transcript preview
  can be shorter than the output returned to the CLI. Older v1 environments use
  a separate compatibility path that recovers output beyond their SSE text cap.
- **V2 event connections can reconnect.** The client resumes from its last
  event cursor without submitting the command again. Missing output or an
  unconfirmed result is reported as an error, never success.
- **No interactive shell.** Commands are dispatched fire-and-forget and their
  lifecycle is observed through an event stream, with no channel for stdin — so
  `scriptit exec -- vim` cannot work. Use one-shot commands, or the app.
- **Update notices, not auto-update.** The client checks at most once a day, in
  the background, and prints one line to stderr when a newer release exists.
  `SCRIPTIT_NO_UPDATE_CHECK=1` silences it.
- **Anonymous usage analytics, opt-out.** Command names and exit codes, never
  their contents or arguments. `DO_NOT_TRACK=1` turns it off.

### Exit codes

| Code | Meaning |
|---|---|
| the command's own | forwarded verbatim, exactly as it exited |
| `2` | called wrong (`invalid_argument`), or not connected (`not_connected`) — run `scriptit auth login` |
| `124` | `--timeout` expired; the command was stopped |
| `125` | it ran, but its status could not be recovered. **Not success.** |
| `130` | you interrupted the client; the command may still be running |

## Environment variables

| Variable | What it does |
|---|---|
| `SCRIPTIT_PROFILE` | use a named profile for one invocation |
| `SCRIPTIT_SESSION` | run in a named session for one invocation |
| `SCRIPTIT_WORKSPACE` | work in a shared workspace's sessions, like `--workspace` |
| `SCRIPTIT_ORGANIZATION_SESSIONS` | work in an organization's sessions: `1` for the selected one, or its name or id |
| `SCRIPTIT_CLIENT` | label the session with the agent driving it (`claude-code`, `codex`, …) |
| `XDG_CONFIG_HOME` | where credentials and state live (default `~/.config`) |

## Contributing

Issues and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md)
for setup and the one architectural rule this repo keeps.

## Security

Found a vulnerability? Please report it privately through GitHub's
[**Report a vulnerability**](https://github.com/script-it/cli/security/advisories/new)
form rather than opening an issue — see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE)
