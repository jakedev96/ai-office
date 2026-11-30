"""Read Codex (CLI/Desktop) rollout files as a second session source for the office.

Codex keeps one JSONL per thread in ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl. Subagents get their
own rollout whose session_meta carries `thread_source: subagent` and `agent_path: /root/<task_name>`.
Only metadata and token counters are read; message content is never parsed.
"""
import calendar
import json
import re
import time
from pathlib import Path

DEFAULT_DIR = Path.home() / ".codex" / "sessions"
INDEX_FILE = Path.home() / ".codex" / "session_index.jsonl"
STALE_TURN_SECONDS = 300


class RolloutTracker:
    def __init__(self):
        self.offset = 0
        self.meta = {}
        self.open_turns = 0
        self.total = None
        self.context = 0
        self.model = None
        self.effort = None
        self.turn_started_at = None
        self.completed_at = None

    def feed(self, path):
        size = path.stat().st_size
        if size < self.offset:
            self.__init__()
        if size == self.offset:
            return
        with path.open("rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read(size - self.offset)
        end = chunk.rfind(b"\n")
        if end == -1:
            return
        self.offset += end + 1
        for line in chunk[:end].splitlines():
            self.consume(line)

    def consume(self, line):
        if b'"session_meta"' not in line and b'"task_' not in line and b'"token_count"' not in line \
                and b'"turn_context"' not in line:
            return
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        payload = entry.get("payload") or {}
        kind = entry.get("type")
        if kind == "session_meta":
            self.meta = self.meta or payload  # forked rollouts replay the parent's meta; keep the first
        elif kind == "turn_context":
            self.model = payload.get("model") or self.model
            self.effort = payload.get("effort") or self.effort
        elif payload.get("type") == "task_started":
            self.open_turns += 1
            self.turn_started_at = iso_ms(entry.get("timestamp")) or self.turn_started_at
        elif payload.get("type") == "task_complete":
            self.open_turns = max(0, self.open_turns - 1)
            self.completed_at = iso_ms(entry.get("timestamp")) or self.completed_at
        elif payload.get("type") == "token_count" and payload.get("info"):
            self.total = payload["info"].get("total_token_usage") or self.total
            last = payload["info"].get("last_token_usage") or {}
            self.context = last.get("input_tokens") or self.context

    def tokens(self):
        if not self.total:
            return None
        cached = self.total.get("cached_input_tokens") or 0
        fresh = max(0, (self.total.get("input_tokens") or 0) - cached)
        return {"input": fresh, "cacheWrite": self.total.get("cache_write_input_tokens") or 0,
                "cacheRead": cached, "output": self.total.get("output_tokens") or 0,
                "total": self.total.get("total_tokens") or 0, "context": self.context,
                "model": self.model, "subagents": 0}


trackers = {}


def thread_names():
    names = {}
    try:
        lines = INDEX_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return names
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        names[item.get("id")] = item.get("thread_name")
    return names


def recent_rollouts(root, window_seconds):
    cutoff = time.time() - window_seconds
    found = []
    for path in Path(root).glob("*/*/*/rollout-*.jsonl"):
        try:
            if path.stat().st_mtime >= cutoff:
                found.append(path)
        except OSError:
            continue
    return found


def role_for(task_name, role_map):
    for rule in role_map:
        if re.search(rule["match"], task_name, re.IGNORECASE):
            return rule["role"]
    return None


def status_of(tracker, mtime, subagent):
    if tracker.open_turns > 0 and time.time() - mtime < STALE_TURN_SECONDS:
        return "working"
    return "done" if subagent else "idle"


def iso_ms(stamp):
    try:
        return int(calendar.timegm(time.strptime((stamp or "")[:19], "%Y-%m-%dT%H:%M:%S")) * 1000)
    except ValueError:
        return None


def started_ms(meta):
    stamp = meta.get("timestamp") or ""
    try:
        return int(calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")) * 1000)
    except ValueError:
        return None


def read_codex(settings):
    """Return {"sessions": [...], "orchestrators": [...]} for recent Codex threads."""
    root = Path(settings.get("sessionsDir") or DEFAULT_DIR).expanduser()
    window = float(settings.get("activeHours", 12)) * 3600
    role_map = settings.get("roleMap", [])
    names = thread_names()
    sessions, orchestrators = [], []
    for path in recent_rollouts(root, window):
        tracker = trackers.setdefault(path, RolloutTracker())
        try:
            tracker.feed(path)
            mtime = path.stat().st_mtime
        except OSError:
            continue
        meta = tracker.meta
        if not meta:
            continue
        subagent = meta.get("thread_source") == "subagent"
        status = status_of(tracker, mtime, subagent)
        base = {"id": meta.get("id"), "status": status, "busy": status == "working",
                "startedAt": started_ms(meta), "tokens": tracker.tokens(), "provider": "codex",
                "effort": tracker.effort, "turnStartedAt": tracker.turn_started_at,
                "lastActiveAt": tracker.completed_at or int(mtime * 1000)}
        task = (meta.get("agent_path") or "").rsplit("/", 1)[-1]
        if subagent:
            role = role_for(task, role_map)
            if role:
                sessions.append({**base, "name": f"{role}-{task}", "role": role})
        elif time.time() - mtime < float(settings.get("rootMinutes", 60)) * 60:
            label = names.get(meta.get("id")) or "Codex"
            orchestrators.append({**base, "name": f"codex: {label}", "role": "orchestrator"})
    return {"sessions": sessions, "orchestrators": orchestrators}
