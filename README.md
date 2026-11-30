# Agent Office

A live office dashboard for [Claude Code](https://claude.com/claude-code) background agents.
An orchestrator skill turns a task into a plan, dispatches each step to a fresh background session
(`claude --bg --agent <role>`), and every session sits at its role's desk while you watch status,
handoffs and token usage in the browser.

- One desk per agent, with personas and 8 avatar themes (RPG, pixel art, spaceship, kitchen, heist,
  noir, mythology, classic) and 10 desk formations.
- Click a desk to attach to its session in a terminal; the `skills` button shows each agent's model
  and the skills it references.
- Timeline of dispatches, status changes and handoffs; archive finished tasks.
- Token usage per session and per desk (read locally from Claude Code transcripts).
- Ships with an orchestrator and three default agents: `implement`, `pr-review` and `git`.
  Your own agents in `.claude/agents/` become desks too.
- Linux and Windows. Local only: the server listens on `127.0.0.1`.

## Requirements

- Claude Code with background sessions (`claude --bg`, `claude agents --json`). Update with
  `claude update` if the setup says they are missing.
- Python 3.9+ (no packages to install).
- `gh` CLI, authenticated, for the `pr-review` and `git` agents.

## Install

### As a Claude Code plugin

```
/plugin marketplace add <owner>/agent-office
/plugin install agent-office@agent-office
```

Then, in the folder where your repositories live:

```
/agent-office:office-setup
```

### Without the plugin system

```bash
git clone <repo-url> agent-office
python3 agent-office/bin/office.py install-skills      # Windows: py -3 agent-office\bin\office.py install-skills
```

Then run `/office-setup` in Claude Code from your workspace folder.

The setup asks a few questions (language, default agents, desks, terminal, theme, start on login),
writes the config, starts the server and prints the URL (default `http://127.0.0.1:4777`).
Re-run it whenever your agents change.

## Use

Ask the orchestrator for work:

```
/office-orchestrator fix the flaky login test in the api repo and open a PR
```

(`/agent-office:office-orchestrator` when installed as a plugin.) It shows a plan, waits for your ok,
dispatches sessions, stops at your gates (diff review, before commit/PR) and runs the
`git → pr-review → git` loop for PRs that need a review.

## The `office` command

`bin/office` (Linux) / `bin\office.cmd` (Windows):

| Command | What it does |
|---|---|
| `office start` / `stop` / `status` | Run the server in the background, stop it, check it |
| `office open` | Open the dashboard (starts it if needed) |
| `office service install` / `uninstall` | Start on login (systemd user unit on Linux, Startup folder on Windows) |
| `office detect` / `apply --answers <file>` | The two steps the setup skill runs |
| `office install-skills` | Copy the skills to `~/.claude/skills` (non-plugin install) |

Config: `~/.config/agent-office/config.json` (Linux) or `%APPDATA%\agent-office\config.json`
(Windows). Handoffs and the timeline live in `<workspace>/.office/`.

## Mirroring external task state

Tools that keep their own JSON state (one file per task list) can appear on the dashboard without
dispatching `claude --bg` sessions: `python3 bin/state_bridge.py --config <config> [--watch 5]`
turns each finished task into a handoff `<officeDir>/<slug>/<role>-<task>.md`. Mapping is configured
under `stateBridge` in the config (`glob`, `slugField`, `tasksField`, `taskRole`, `statusMap`,
`verificationRole`, `sinceDays`). Bridge-written files carry a marker and are the only ones it removes.

## Codex sessions

Set `"codex": {"enabled": true, "roleMap": [{"match": "review|verif", "role": "my-reviewer"}, {"match": ".", "role": "implement"}]}`
in the config to also read Codex rollouts (`~/.codex/sessions`). Codex subagents (`thread_source: subagent`,
`agent_path: /root/<name>`) sit at the desk whose rule matches `<name>`; recent top-level Codex threads show
on the orchestrator desk. Only metadata and token counters are read, never message content. Codex sessions
are not attachable from the desk (no `claude attach`).

## Focus a desktop app instead of a terminal

Clicking a desk can bring a Windows desktop app to the front (works from WSL through `powershell.exe`):
`"focus": {"codex": {"process": "ChatGPT"}, "claude": {"process": "claude"}}`. Optional `"title"` narrows the
window by a title fragment. A provider without a `focus` entry keeps the old behavior (`claude attach` in a terminal;
Codex returns 501).

## How it works

- `server/office_server.py` polls `claude agents --json --all`, maps each background session to a
  desk by its name prefix (`<role>-<task>`), reads handoff files from `.office/<task>/` and token
  usage from `~/.claude/projects/**.jsonl`, and serves the single-page UI in `ui/`.
- The orchestrator is detected as the live session that loaded the `office-orchestrator` skill.
- `templates/agents/` holds the default agents; the setup copies them into the workspace's
  `.claude/agents/` and never overwrites existing files.

Token counts come from Claude Code's local transcript format, which is not a public API; if it
changes, the desks simply stop showing tokens. Most of a long session's total is cache reads,
which cost a fraction of new tokens.

## Notes on Windows and WSL

- Desks open sessions in Windows Terminal (`wt`) or a new `cmd` window.
- If Claude Code runs inside WSL, install and run the office inside WSL too.
