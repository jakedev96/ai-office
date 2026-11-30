#!/usr/bin/env python3
"""Mirror an external JSON task-state file into office handoffs.

Tools that keep their own state (one JSON file per demand) can show up on the dashboard without
dispatching `claude --bg` sessions: each finished task becomes `<officeDir>/<slug>/<role>-<task>.md`
with the front matter the office server already reads (`role`, `status`).

Config (`stateBridge` key in the office config):
  glob, slugField, tasksField, taskRole, statusMap, verificationField, verificationRole, verdictMap, sinceDays (skip state files not modified in N days; 0 = all)
"""
import argparse
import json
import os
import time
from pathlib import Path

MARKER = "<!-- state-bridge -->"
DEFAULTS = {
    "glob": ".sdd/state/state-*.json",
    "slugField": "demand",
    "tasksField": "tasks",
    "taskRole": "implement",
    "statusMap": {"done": "done", "blocked": "blocked"},
    "verificationField": "verification",
    "verificationRole": None,
    "verdictMap": {"PASS": "done", "FAIL": "blocked"},
    "sinceDays": 7,
}


def load_config(path):
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    workspace = Path(os.path.expanduser(raw["workspace"])).resolve()
    office = Path(os.path.expanduser(raw.get("officeDir", ".office")))
    office = office if office.is_absolute() else workspace / office
    return workspace, office, {**DEFAULTS, **raw.get("stateBridge", {})}


def render(role, status, title, lines):
    body = "\n".join(f"- {line}" for line in lines if line)
    return f"---\nrole: {role}\nstatus: {status}\n---\n{MARKER}\n## Result\n{title}\n\n{body}\n"


def task_handoff(bridge, task_id, task):
    status = bridge["statusMap"].get(task.get("status"))
    if status is None:
        return None
    lines = [task.get("repo"), task.get("evidence"), " ".join(task.get("commits") or [])]
    return f"{bridge['taskRole']}-{task_id}.md", render(bridge["taskRole"], status, task.get("desc", ""), lines)


def verification_handoff(bridge, state):
    role, data = bridge["verificationRole"], state.get(bridge["verificationField"])
    if not role or not isinstance(data, dict):
        return None
    status = bridge["verdictMap"].get(data.get("verdict"))
    if status is None:
        return None
    return f"{role}-verify.md", render(role, status, f"verdict {data.get('verdict')}", [data.get("sensor")])


def handoffs_of(bridge, state):
    found = [task_handoff(bridge, tid, t) for tid, t in (state.get(bridge["tasksField"]) or {}).items()]
    found.append(verification_handoff(bridge, state))
    return dict(item for item in found if item)


def write_if_changed(path, content):
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.write_text(content, encoding="utf-8")
    return True


def sync_demand(office, slug, wanted):
    target = office / slug
    target.mkdir(parents=True, exist_ok=True)
    changed = sum(write_if_changed(target / name, text) for name, text in wanted.items())
    for stale in target.glob("*.md"):
        if stale.name not in wanted and MARKER in stale.read_text(encoding="utf-8"):
            stale.unlink()
            changed += 1
    return changed


def is_old(file, days):
    return bool(days) and time.time() - file.stat().st_mtime > days * 86400


def sync_all(workspace, office, bridge):
    changed = 0
    for file in sorted(workspace.glob(bridge["glob"])):
        if is_old(file, bridge["sinceDays"]):
            continue
        try:
            state = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        slug = state.get(bridge["slugField"])
        if slug:
            changed += sync_demand(office, slug, handoffs_of(bridge, state))
    return changed


def main():
    parser = argparse.ArgumentParser(description="Mirror JSON task state into office handoffs")
    parser.add_argument("--config", required=True)
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="repeat every N seconds")
    args = parser.parse_args()
    workspace, office, bridge = load_config(args.config)
    while True:
        print(f"synced, {sync_all(workspace, office, bridge)} file(s) changed", flush=True)
        if not args.watch:
            break
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
