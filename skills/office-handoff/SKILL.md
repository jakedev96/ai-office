---
name: office-handoff
description: Protocol for an agent session dispatched by the office orchestrator — where to write the result and how to signal it is done. Applies when the prompt has a `HANDOFF:` line.
---

# Office Handoff

Applies when the prompt has a `HANDOFF: <path>` line (the session was dispatched by the
orchestrator).

## Rules

- Do the work exactly as your agent definition says. The handoff changes only where the result
  goes, never your own gates (asking the user, never committing on your own, etc.).
- Questions that need the user: ask them in this session (the user attaches to it). Don't guess to
  avoid blocking.
- Finish by writing the handoff file, once, at the very end: the orchestrator treats its existence
  as "done".
- Never work around a Claude Code guard (permission denial, sandbox, worktree isolation) by reaching
  the same result another way. Stop and ask in this session.
- The repository checkout is shared with the user and other sessions: never `git stash`,
  `git checkout <other ref>`, `git reset` or switch branches to compare with the base. Need the
  base? Use a temporary `git worktree add` outside the repository and remove it afterwards. The only
  branch switch allowed is the one the prompt asks for, before any edit.
- If the work cannot be finished (blocked, access denied, user declined), still write the handoff
  with `status: blocked` and the reason.

## Handoff file

```markdown
---
role: <agent name>
status: done | blocked
---

## Result
<your normal final output, complete>

## Files touched
- `repo/path` — what changed (or "none")

## Pending for the orchestrator
- <decision, question or next step> (or "none")
```

Never put secrets or personal data in the file — use masked placeholders.
