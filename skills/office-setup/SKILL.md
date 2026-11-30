---
name: office-setup
description: >-
  Sets up the Agent Office on this machine: detects the OS, terminal and Claude Code version,
  discovers the user's agents, installs the default agents (implement, pr-review, git) when wanted,
  writes the office config and starts the dashboard. Re-run it whenever agents change. Use when the
  user says "set up the office", "configure agent office", or invokes /office-setup.
---

# Office Setup

Interview the user briefly, then let the `office` CLI do the deterministic work. Speak the user's
language throughout.

## 1. Find the CLI
`<this skill's base directory>/../../bin/office.py`. If it doesn't exist (skills copied with
`office install-skills`), read the package root from the `package-root` file in the config directory
(`~/.config/agent-office/` on Linux, `%APPDATA%\agent-office\` on Windows). Run it with `python3`
on Linux and `py -3` (or `python`) on Windows. Below, `office` means that command.

## 2. Detect
Run `office detect --workspace <workspace>` where the workspace is the current working directory
unless the user names another one (the folder their repositories live in). Read the JSON:

- `claude.supportsBackground` false → stop: the office needs `claude --bg` and `claude agents --json`.
  Tell the user to update Claude Code (`claude update`) and run the setup again.
- `wsl` true → confirm that Claude Code itself runs inside WSL; the office must run on the same side
  as `claude`.
- `existingConfig` present → this is a re-run: keep its answers as defaults and only ask what changed.

## 3. Interview (one message, defaults pre-filled)
Ask everything in a single message with a recommended default for each, and accept "ok" for all:

1. **Language** of the dashboard and personas: `pt-BR` or `en` (default: the language the user writes in).
2. **Default agents**: install `implement`, `pr-review` and `git` into `<workspace>/.claude/agents/`?
   (default: yes for those not already present; existing files are never overwritten).
3. **Desks**: which agents get a desk — list `detect.agents` plus the defaults; default all of them.
   The orchestrator always has a desk and is not an agent file.
4. **Terminal** used when a desk is clicked to open a session: one of `detect.terminals`
   (default: the first one). None available → sessions are opened with `claude attach <id>` by hand.
5. **Avatar theme**: rpg, pixel, space, kitchen, heist, noir, myth or classic (default: rpg; it can
   be changed later in the dashboard).
6. **Start on login**: `systemd` (Linux) / `startup` (Windows) or `none` (default: none; `office start`
   works anytime).
7. **Token usage** on the desks (read from the local Claude Code transcripts): default yes.

## 4. Apply
Write the answers to a temporary JSON file and run `office apply --answers <file>`:

```json
{
  "workspace": "<absolute path>",
  "language": "pt-BR",
  "installAgents": ["implement", "pr-review", "git"],
  "roles": ["implement", "pr-review", "git"],
  "roleOverrides": {},
  "terminal": "gnome-terminal",
  "theme": "rpg",
  "service": "none",
  "tokens": true,
  "orchestrator": {"skill": "office-orchestrator"}
}
```

- `roles` is the ordered list of agent keys that get desks (order = flow order in formations).
- `roleOverrides` is optional: `{"<key>": {"label": "...", "avatar": "<archetype>"}}`. Archetypes:
  leader, planner, investigator, builder, tester, auditor, explorer, scribe, judge, sage. The CLI
  picks one from the agent's name and description when not given.
- When this plugin is installed as a Claude Code plugin, the orchestrator skill is invoked as
  `agent-office:office-orchestrator`; keep `"skill": "office-orchestrator"` — the server matches
  both forms.

Show the user the resulting desks (persona · role, archetype) and the agents installed or skipped.

## 5. Start and verify
1. `office start` (skip if the service was installed and `office status` already shows it running).
2. `office status` must report `running: true`. Otherwise read the log path it prints and fix the
   cause (port in use → re-run apply with another `port`).
3. Tell the user the URL and how to use it: run the `office-orchestrator` skill with a task; each
   dispatched session appears on its role's desk; click a desk to attach; the `skills` button shows
   each agent's model and skills.

## Rules
- Never overwrite existing agent files or configs without asking (apply keeps a `.bak` of the config).
- Never install system packages; Python 3.9+ and Claude Code are the only requirements.
- The dashboard only listens on 127.0.0.1.
