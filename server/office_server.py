#!/usr/bin/env python3
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_source  # noqa: E402
import plan_usage  # noqa: E402
import window_focus  # noqa: E402

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
UI_DIR = PACKAGE_ROOT / "ui"
UI_FILE = UI_DIR / "index.html"
AVATARS_DIR = UI_DIR / "avatars"
AVATAR_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml"}
PROJECTS_DIR = Path.home() / ".claude" / "projects"
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SKILL_FILE_REF = re.compile(r"([A-Za-z0-9][A-Za-z0-9_-]*)\.skill\.md")
SKILL_DIR_REF = re.compile(r"skills/([A-Za-z0-9][A-Za-z0-9_-]*)/")
SKILL_INLINE_REF = re.compile(r"`/?(?:[A-Za-z0-9_-]+:)?([A-Za-z0-9][A-Za-z0-9_-]*)`")
LINKED_DOC_REF = re.compile(r"([A-Za-z0-9_./~-]+\.md)")
ACTIVE_POLL_SECONDS = 3
IDLE_POLL_SECONDS = 15
TERMINAL_STARTUP_SECONDS = 1.5
IS_WINDOWS = os.name == "nt"


def default_config_path():
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "agent-office" / "config.json"


def expand(path, workspace):
    candidate = Path(os.path.expandvars(os.path.expanduser(str(path))))
    return candidate if candidate.is_absolute() else workspace / candidate


class Config:
    def __init__(self, path):
        self.path = Path(path)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.raw = raw
        self.workspace = Path(os.path.expanduser(raw["workspace"])).resolve()
        self.office_dir = expand(raw.get("officeDir", ".office"), self.workspace)
        self.events_file = self.office_dir / "events.jsonl"
        self.usage_file = self.office_dir / "usage.jsonl"
        self.usage_backfill_days = int(raw.get("usageBackfillDays", 30))
        self.archive_dir = self.office_dir / "_archive"
        self.port = int(os.environ.get("OFFICE_PORT") or raw.get("port", 4777))
        self.language = raw.get("language", "en")
        self.theme = raw.get("theme", "rpg")
        self.tokens = raw.get("tokens", True)
        self.plan_usage = raw.get("planUsage", True)
        self.codex = raw.get("codex") or {}
        self.focus = raw.get("focus") or {}
        self.claude = shutil.which(raw.get("claudeBin") or "claude") or raw.get("claudeBin") or "claude"
        self.terminal = raw.get("terminal") or []
        self.roles = raw.get("roles", [])
        self.role_keys = [role["key"] for role in self.roles]
        self.orchestrator = raw.get("orchestrator", {})
        self.orchestrator_skill = self.orchestrator.get("skill", "office-orchestrator")
        self.agent_dirs = [expand(d, self.workspace) for d in raw.get("agentDirs", [".claude/agents", "~/.claude/agents"])]
        self.skill_dirs = [expand(d, self.workspace) for d in raw.get("skillDirs", [".claude/skills", "~/.claude/skills"])]
        self.skill_dirs.append(PACKAGE_ROOT / "skills")

    def public(self):
        return {
            "language": self.language,
            "theme": self.theme,
            "tokens": self.tokens,
            "planUsage": self.plan_usage,
            "officeDir": str(self.office_dir),
            "orchestrator": {k: self.orchestrator.get(k) for k in ("label", "initials", "avatar")},
            "roles": [{k: role.get(k) for k in ("key", "label", "initials", "avatar")} for role in self.roles],
        }


CONFIG = None
state_lock = threading.Lock()
current = {"sessions": [], "orchestrators": [], "tasks": [], "events": [], "updatedAt": 0,
           "activity": {"totalMs": 0, "working": 0, "state": "inactive", "idleMs": 0}}
IDLE_RESET_SECONDS = 120
activity_clock = {"last": None, "working": 0, "idleSince": None}
known_sessions = {}
known_handoffs = {}
ledger = {}


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def role_of(name):
    for role in sorted(CONFIG.role_keys, key=len, reverse=True):
        if name.startswith(role + "-"):
            return role
    return None


def session_status(raw):
    return raw.get("state") or raw.get("status") or "unknown"


def skill_matches(name):
    return name == CONFIG.orchestrator_skill or name.endswith(":" + CONFIG.orchestrator_skill)


class TranscriptUsage:
    def __init__(self):
        self.offset = 0
        self.by_message = {}
        self.last_context = 0
        self.model = None
        self.agent_setting = None
        self.agent_name = None
        self.loaded_orchestrator = False
        self.max_context = 0
        self.first_at = None
        self.last_at = None

    def feed(self, path):
        try:
            size = path.stat().st_size
        except OSError:
            return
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
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        kind = entry.get("type")
        if self.agent_name is None and entry.get("agentName"):
            self.agent_name = entry["agentName"]
        if kind == "agent-setting":
            self.agent_setting = entry.get("agentSetting")
            return
        if kind == "user":
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, str) and "<command-name>" in content:
                for name in re.findall(r"<command-name>/?([^<]+)</command-name>", content):
                    if skill_matches(name.strip()):
                        self.loaded_orchestrator = True
            return
        if kind != "assistant":
            return
        message = entry.get("message") or {}
        usage = message.get("usage") or {}
        if usage:
            counts = (
                usage.get("input_tokens") or 0,
                usage.get("cache_creation_input_tokens") or 0,
                usage.get("cache_read_input_tokens") or 0,
                usage.get("output_tokens") or 0,
                (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0,
            )
            self.by_message[message.get("id") or entry.get("uuid")] = counts
            self.last_context = counts[0] + counts[1] + counts[2]
            self.max_context = max(self.max_context, self.last_context)
            stamp = entry.get("timestamp")
            if stamp:
                self.first_at = self.first_at or stamp
                self.last_at = stamp
            self.model = message.get("model") or self.model
        if not self.loaded_orchestrator:
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill" \
                        and skill_matches(str((block.get("input") or {}).get("skill", ""))):
                    self.loaded_orchestrator = True
                    break

    def is_orchestrator(self):
        return self.agent_setting == "orchestrator" or self.loaded_orchestrator

    def totals(self):
        sums = [0, 0, 0, 0, 0]
        for counts in self.by_message.values():
            for i, value in enumerate(counts):
                sums[i] += value
        return sums


transcript_cache = {}
transcript_paths = {}


def project_dir(cwd):
    return PROJECTS_DIR / re.sub(r"[^A-Za-z0-9]", "-", cwd or str(CONFIG.workspace))


def find_transcript(item):
    key = item.get("sessionId") or item.get("id") or item.get("name")
    if key in transcript_paths:
        return transcript_paths[key]
    folder = project_dir(item.get("cwd"))
    for candidate_id in (item.get("sessionId"), item.get("id")):
        if not candidate_id:
            continue
        candidate = folder / f"{candidate_id}.jsonl"
        if candidate.is_file():
            transcript_paths[key] = candidate
            return candidate
        if PROJECTS_DIR.is_dir():
            for match in PROJECTS_DIR.glob(f"*/{candidate_id}.jsonl"):
                transcript_paths[key] = match
                return match
    name = item.get("name")
    if not name or not folder.is_dir():
        return None
    marker = f'"agentName":"{name}"'.encode()
    since = (item.get("startedAt") or 0) / 1000 - 120
    for candidate in sorted(folder.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True):
        if candidate.stat().st_mtime < since:
            break
        with candidate.open("rb") as fh:
            if marker in fh.read(4096):
                transcript_paths[key] = candidate
                return candidate
    return None


def usage_of(path):
    tracker = transcript_cache.setdefault(path, TranscriptUsage())
    tracker.feed(path)
    return tracker


CACHE_WRITE_5M_WEIGHT = 1.25
CACHE_WRITE_1H_WEIGHT = 2.0
CACHE_READ_WEIGHT = 0.1
OUTPUT_WEIGHT = 5.0


def weighted_tokens(fresh, cache_write_5m, cache_write_1h, cache_read, output):
    return round(fresh + cache_write_5m * CACHE_WRITE_5M_WEIGHT + cache_write_1h * CACHE_WRITE_1H_WEIGHT
                 + cache_read * CACHE_READ_WEIGHT + output * OUTPUT_WEIGHT)


def session_tokens(path):
    main = usage_of(path)
    sums = main.totals()
    subagents = 0
    sub_dir = path.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for sub_path in sub_dir.glob("*.jsonl"):
            subagents += 1
            for i, value in enumerate(usage_of(sub_path).totals()):
                sums[i] += value
    return {
        "input": sums[0], "cacheWrite": sums[1], "cacheRead": sums[2], "output": sums[3],
        "total": sum(sums[:4]), "weighted": weighted_tokens(sums[0], sums[1] - sums[4], sums[4], sums[2], sums[3]),
        "context": main.last_context, "model": main.model, "subagents": subagents,
        "maxContext": main.max_context, "turns": len(main.by_message),
        "firstAt": main.first_at, "lastAt": main.last_at,
    }


def role_effort(role):
    definition = agent_definition(role)
    return front_matter_field(read_text(definition), "effort") or None if definition else None


def read_sessions():
    try:
        out = subprocess.run(
            [CONFIG.claude, "agents", "--json", "--all"],
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        ).stdout
        raw = json.loads(out or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return None
    sessions = []
    orchestrators = []
    for item in raw:
        name = item.get("name") or ""
        role = role_of(name)
        path = None
        try:
            path = find_transcript(item)
        except OSError:
            path = None
        tokens = session_tokens(path) if (path and CONFIG.tokens) else None
        entry = {
            "id": item.get("id") or item.get("sessionId"),
            "name": name,
            "status": session_status(item),
            "busy": item.get("status") == "busy",
            "startedAt": item.get("startedAt"),
            "tokens": tokens,
            "transcriptId": path.stem if path else None,
            "effort": role_effort(role) if role else None,
        }
        if item.get("kind") == "background" and role is not None:
            sessions.append({**entry, "role": role})
        elif path and usage_of(path).is_orchestrator():
            orchestrators.append({**entry, "role": "orchestrator"})
    if CONFIG.codex.get("enabled"):
        extra = codex_source.read_codex(CONFIG.codex)
        sessions += [s for s in extra["sessions"] if s["role"] in CONFIG.role_keys]
        orchestrators += extra["orchestrators"]
    return {"sessions": sessions, "orchestrators": orchestrators}


def parse_front_matter(text):
    meta = {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            for line in text[3:end].splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    meta[key.strip()] = value.strip()
    return meta


def front_matter_field(text, field):
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    if end == -1:
        return ""
    lines = text[3:end].splitlines()
    for i, line in enumerate(lines):
        if not line.startswith(field + ":"):
            continue
        value = line.split(":", 1)[1].strip()
        if value not in (">", ">-", "|", "|-"):
            return value.strip("'\"")
        folded = []
        for follow in lines[i + 1:]:
            if follow and not follow[0].isspace():
                break
            folded.append(follow.strip())
        return " ".join(part for part in folded if part)
    return ""


def skill_path(name):
    if not SKILL_NAME.match(name):
        return None
    for folder in CONFIG.skill_dirs:
        for candidate in (folder / f"{name}.skill.md", folder / name / "SKILL.md"):
            if candidate.is_file():
                return candidate
    return None


def skill_refs(text):
    found = []
    for line in text.splitlines():
        found.extend(SKILL_FILE_REF.findall(line))
        found.extend(SKILL_DIR_REF.findall(line))
        found.extend(SKILL_INLINE_REF.findall(line))
    return found


def agent_definition(key):
    role = next((r for r in CONFIG.roles if r["key"] == key), {})
    if role.get("agentFile"):
        path = expand(role["agentFile"], CONFIG.workspace)
        if path.is_file():
            return path
    for folder in CONFIG.agent_dirs:
        candidate = folder / f"{key}.md"
        if candidate.is_file():
            return candidate
    return None


def linked_docs(text, base):
    docs = []
    workspace = CONFIG.workspace.resolve()
    for ref in LINKED_DOC_REF.findall(text):
        for root in (CONFIG.workspace, base):
            candidate = expand(ref, root).resolve()
            if candidate.is_file() and (workspace in candidate.parents or base.resolve() in candidate.parents) \
                    and candidate.name.endswith(".agent.md"):
                docs.append(candidate)
                break
    return docs


def role_info(key):
    if key == "orchestrator":
        definition_path = skill_path(CONFIG.orchestrator_skill)
    else:
        definition_path = agent_definition(key)
    definition = read_text(definition_path) if definition_path else ""
    texts = [definition]
    extra = linked_docs(definition, definition_path.parent) if definition_path else []
    texts.extend(read_text(doc) for doc in extra)
    names = []
    for text in texts:
        for name in skill_refs(text):
            if name not in names and name != CONFIG.orchestrator_skill and skill_path(name):
                names.append(name)
    return {
        "model": front_matter_field(definition, "model") or None,
        "description": front_matter_field(definition, "description"),
        "agentFile": str(definition_path) if definition_path else None,
        "skills": [
            {"name": name, "description": front_matter_field(read_text(skill_path(name)), "description")}
            for name in names
        ],
    }


def read_roles():
    return {key: role_info(key) for key in ["orchestrator", *CONFIG.role_keys]}


def read_tasks():
    tasks = []
    if not CONFIG.office_dir.is_dir():
        return tasks
    for task_dir in sorted(CONFIG.office_dir.iterdir()):
        if not task_dir.is_dir() or task_dir.name.startswith("_"):
            continue
        handoffs = []
        for file in sorted(task_dir.glob("*.md")):
            meta = parse_front_matter(read_text(file))
            handoffs.append({
                "file": f"{task_dir.name}/{file.name}",
                "role": meta.get("role", file.stem.split("-")[0]),
                "status": meta.get("status", "?"),
                "mtime": file.stat().st_mtime * 1000,
            })
        tasks.append({"slug": task_dir.name, "handoffs": handoffs})
    return tasks


def task_of(name, role):
    if role in (None, "orchestrator") or not name.startswith(role + "-"):
        return None
    return name[len(role) + 1:]


def usage_record(session_id, name, role, tokens, effort, source):
    return {
        "at": time.time() * 1000, "source": source, "sessionId": session_id, "name": name, "role": role,
        "task": task_of(name, role), "model": tokens.get("model"), "effort": effort,
        "startedAt": tokens.get("firstAt"), "endedAt": tokens.get("lastAt"), "turns": tokens.get("turns"),
        "input": tokens["input"], "cacheWrite": tokens["cacheWrite"], "cacheRead": tokens["cacheRead"],
        "output": tokens["output"], "weighted": tokens["weighted"], "maxContext": tokens.get("maxContext"),
        "subagents": tokens["subagents"],
    }


def load_ledger():
    recorded = {}
    for line in read_text(CONFIG.usage_file).splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        recorded[record.get("sessionId")] = record.get("weighted")
    return recorded


def append_usage(record):
    CONFIG.office_dir.mkdir(parents=True, exist_ok=True)
    with CONFIG.usage_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    ledger[record["sessionId"]] = record["weighted"]


def record_finished_usage(sessions, orchestrators):
    for session in [*sessions, *orchestrators]:
        tokens = session.get("tokens")
        transcript_id = session.get("transcriptId")
        if session.get("provider", "claude") != "claude" or not tokens or not transcript_id or is_active(session):
            continue
        if ledger.get(transcript_id) == tokens["weighted"]:
            continue
        append_usage(usage_record(transcript_id, session["name"], session["role"], tokens, session.get("effort"), "live"))


def backfill_usage(days):
    folder = project_dir(None)
    if not folder.is_dir():
        return
    since = time.time() - days * 86400
    for path in folder.glob("*.jsonl"):
        try:
            if path.stat().st_mtime < since or path.stem in ledger:
                continue
        except OSError:
            continue
        tracker = usage_of(path)
        if tracker.is_orchestrator():
            role = "orchestrator"
        elif tracker.agent_setting in CONFIG.role_keys:
            role = tracker.agent_setting
        else:
            continue
        tokens = session_tokens(path)
        name = tracker.agent_name or role
        if path.stem not in ledger:
            append_usage(usage_record(path.stem, name, role, tokens, role_effort(role) if role != "orchestrator" else None, "backfill"))


def append_event(event):
    CONFIG.office_dir.mkdir(parents=True, exist_ok=True)
    with CONFIG.events_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def load_events(limit=200):
    if not CONFIG.events_file.exists():
        return []
    events = []
    for line in read_text(CONFIG.events_file).splitlines()[-limit:]:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def diff_and_record(sessions, tasks, first_run):
    now = time.time() * 1000
    for session in sessions:
        previous = known_sessions.get(session["id"])
        if previous is None and not first_run:
            append_event({"at": now, "type": "dispatch", "session": session["name"], "role": session["role"]})
        elif previous is not None and previous != session["status"]:
            append_event({"at": now, "type": "status", "session": session["name"], "role": session["role"],
                          "from": previous, "to": session["status"]})
        known_sessions[session["id"]] = session["status"]
    for task in tasks:
        for handoff in task["handoffs"]:
            if handoff["file"] not in known_handoffs and not first_run:
                append_event({"at": now, "type": "handoff", "file": handoff["file"], "role": handoff["role"],
                              "status": handoff["status"]})
            known_handoffs[handoff["file"]] = handoff["mtime"]


def seed_activity(sessions, now):
    """On startup, count from when the running agents' current turns began (not from server start)."""
    starts = [s["turnStartedAt"] for s in sessions
              if (s["status"] == "working" or s["busy"]) and s.get("turnStartedAt")]
    return now - min(starts) if starts else 0


def update_activity(sessions, now):
    """Wall-clock time with at least one agent working; frozen while nobody works, reset after IDLE_RESET_SECONDS idle."""
    clock = activity_clock
    working = sum(1 for s in sessions if s["status"] == "working" or s["busy"])
    total = current["activity"]["totalMs"]
    if clock["last"] is None and working:
        total = seed_activity(sessions, now)
    elif clock["last"] is not None:
        total += (now - clock["last"]) if clock["working"] else 0
    if working:
        clock["idleSince"], state, idle_ms = None, "working", 0
    else:
        clock["idleSince"] = clock["idleSince"] or now
        idle_ms = now - clock["idleSince"]
        if idle_ms >= IDLE_RESET_SECONDS * 1000:
            total, state = 0, "inactive"
        else:
            state = "idle" if total else "inactive"
    clock["last"], clock["working"] = now, working
    current["activity"] = {"totalMs": total, "working": working, "state": state, "idleMs": idle_ms}


def tracked_agents(snapshot):
    """Sessions plus Codex root threads: a plain Codex chat (no subagents) still feeds timeline and timer."""
    roots = [o for o in snapshot["orchestrators"] if o.get("provider") == "codex"]
    return snapshot["sessions"] + roots


def poller():
    first_run = True
    if CONFIG.tokens:
        backfill_usage(CONFIG.usage_backfill_days)
    while True:
        snapshot = read_sessions()
        tasks = read_tasks()
        with state_lock:
            if snapshot is not None:
                agents = tracked_agents(snapshot)
                diff_and_record(agents, tasks, first_run)
                update_activity(agents, time.time() * 1000)
                current["sessions"] = snapshot["sessions"]
                current["orchestrators"] = snapshot["orchestrators"]
                if CONFIG.tokens:
                    record_finished_usage(snapshot["sessions"], snapshot["orchestrators"])
                first_run = False
            current["tasks"] = tasks
            current["events"] = load_events()
            current["updatedAt"] = time.time() * 1000
        active = any(is_active(s) for s in current["sessions"])
        time.sleep(ACTIVE_POLL_SECONDS if active else IDLE_POLL_SECONDS)


def is_active(session):
    return session["status"] in ("working", "blocked") or session["busy"]


def has_active_session(slug):
    suffix = "-" + slug
    return any(s["name"].endswith(suffix) and is_active(s) for s in current["sessions"])


def run_claude(*args):
    try:
        result = subprocess.run(
            [CONFIG.claude, *args], cwd=str(CONFIG.workspace), capture_output=True, text=True,
            encoding="utf-8", stdin=subprocess.DEVNULL, timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return result.returncode == 0


def clean_sessions():
    with state_lock:
        claude_sessions = [s for s in current["sessions"] if s.get("provider", "claude") == "claude"]
        idle = [s for s in claude_sessions if not is_active(s)]
        kept = len(claude_sessions) - len(idle)
    removed = []
    failed = []
    for session in idle:
        if session["status"] != "done":
            run_claude("stop", session["id"])
        (removed if run_claude("rm", session["id"]) else failed).append(session)
    snapshot = read_sessions()
    with state_lock:
        for session in removed:
            known_sessions.pop(session["id"], None)
        if removed:
            append_event({"at": time.time() * 1000, "type": "clean", "count": len(removed)})
        if snapshot is not None:
            current["sessions"] = snapshot["sessions"]
            current["orchestrators"] = snapshot["orchestrators"]
        current["events"] = load_events()
        current["updatedAt"] = time.time() * 1000
    payload = {"removed": len(removed), "kept": kept, "failed": [s["name"] for s in failed]}
    return (500 if failed else 200), json.dumps(payload)


def valid_slug(slug):
    if not slug or slug in (".", "..") or ".." in slug or "/" in slug or "\\" in slug or "\0" in slug or ":" in slug:
        return False
    return not slug.startswith("_") and not slug.startswith(".")


def archive_task(slug):
    if not valid_slug(slug):
        return 400, "invalid slug"
    root = CONFIG.office_dir.resolve()
    source = (CONFIG.office_dir / slug).resolve()
    if root not in source.parents or source.parent != root or not source.is_dir():
        return 404, "task not found"
    with state_lock:
        if has_active_session(slug):
            return 409, "a session for this task is still active"
        CONFIG.archive_dir.mkdir(exist_ok=True)
        destination = CONFIG.archive_dir / slug
        n = 1
        while destination.exists():
            destination = CONFIG.archive_dir / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}-{n}"
            n += 1
        try:
            shutil.move(str(source), str(destination))
        except OSError as err:
            return 500, f"archive failed: {err.strerror or err}"
        append_event({"at": time.time() * 1000, "type": "archive", "slug": slug})
        for key in [k for k in known_handoffs if k.startswith(slug + "/")]:
            del known_handoffs[key]
        current["tasks"] = read_tasks()
        current["events"] = load_events()
        current["updatedAt"] = time.time() * 1000
    return 200, "ok"


def terminal_command(session):
    if not CONFIG.terminal:
        return None
    values = {"title": session["name"], "session": session["id"], "claude": CONFIG.claude,
              "workspace": str(CONFIG.workspace)}
    return [part.format(**values) for part in CONFIG.terminal]


def record_open(session):
    with state_lock:
        append_event({"at": time.time() * 1000, "type": "open", "session": session["name"]})
        current["events"] = load_events()
        current["updatedAt"] = time.time() * 1000


def open_session(session_id):
    with state_lock:
        session = next((s for s in current["sessions"] if s["id"] == session_id), None)
    if session is None:
        return 404, "session not found"
    provider = session.get("provider", "claude")
    if provider in CONFIG.focus:
        status, message = window_focus.focus_window(CONFIG.focus[provider])
        if status == 200:
            record_open(session)
        return status, message
    if provider == "codex":
        return 501, 'Codex session: add "focus": {"codex": {"process": "<app process>"}} to the config'
    command = terminal_command(session)
    if not command:
        return 501, f"no terminal configured; run: claude attach {session_id}"
    error_log = tempfile.TemporaryFile()
    kwargs = {"cwd": str(CONFIG.workspace), "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": error_log}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **kwargs)
    except OSError as err:
        error_log.close()
        return 500, f"could not open the terminal: {err.strerror or err}"
    try:
        exit_code = process.wait(timeout=TERMINAL_STARTUP_SECONDS)
    except subprocess.TimeoutExpired:
        exit_code = None
    if exit_code:
        error_log.seek(0)
        stderr_lines = [line.strip() for line in error_log.read().decode("utf-8", "replace").splitlines() if line.strip()]
        error_log.close()
        reason = stderr_lines[-1] if stderr_lines else f"exit code {exit_code}"
        return 500, f"terminal exited at startup: {reason}"
    if exit_code is None:
        threading.Thread(target=lambda: (process.wait(), error_log.close()), daemon=True).start()
    else:
        error_log.close()
    record_open(session)
    return 200, "ok"


def inside(target, roots):
    resolved = target.resolve()
    return any(root.resolve() in resolved.parents for root in roots)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def send_body(self, status, body, content_type):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload):
        self.send_body(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")

    def not_found(self):
        self.send_body(404, "not found", "text/plain; charset=utf-8")

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/":
            self.send_body(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/config":
            self.send_json(CONFIG.public())
        elif url.path == "/api/state":
            with state_lock:
                payload = {**current, "roles": CONFIG.role_keys}
            if CONFIG.plan_usage:
                payload["planUsage"] = plan_usage.snapshot()
            self.send_json(payload)
        elif url.path == "/api/roles":
            self.send_json(read_roles())
        elif url.path == "/api/skill":
            target = skill_path(query.get("name", [""])[0])
            if target is None or not inside(target, CONFIG.skill_dirs):
                self.not_found()
                return
            self.send_body(200, read_text(target), "text/plain; charset=utf-8")
        elif url.path.startswith("/avatars/"):
            target = (AVATARS_DIR / url.path[len("/avatars/"):]).resolve()
            content_type = AVATAR_TYPES.get(target.suffix.lower())
            if content_type is None or AVATARS_DIR.resolve() not in target.parents or not target.is_file():
                self.not_found()
                return
            self.send_body(200, target.read_bytes(), content_type)
        elif url.path == "/api/handoff":
            target = (CONFIG.office_dir / query.get("file", [""])[0]).resolve()
            if target.suffix != ".md" or CONFIG.office_dir.resolve() not in target.parents or not target.is_file():
                self.not_found()
                return
            self.send_body(200, read_text(target), "text/plain; charset=utf-8")
        else:
            self.not_found()

    def do_POST(self):
        url = urlparse(self.path)
        if url.path not in ("/api/archive", "/api/open", "/api/clean-sessions"):
            self.not_found()
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin not in (f"http://127.0.0.1:{CONFIG.port}", f"http://localhost:{CONFIG.port}"):
            self.send_body(403, "origin not allowed", "text/plain; charset=utf-8")
            return
        if self.headers.get("X-Office") != "1":
            self.send_body(400, "missing X-Office header", "text/plain; charset=utf-8")
            return
        query = parse_qs(url.query)
        if url.path == "/api/clean-sessions":
            status, body = clean_sessions()
            self.send_body(status, body, "application/json; charset=utf-8")
            return
        if url.path == "/api/open":
            status, message = open_session(query.get("session", [""])[0])
        else:
            status, message = archive_task(query.get("slug", [""])[0])
        self.send_body(status, message, "text/plain; charset=utf-8")


def main():
    global CONFIG
    parser = argparse.ArgumentParser(description="Agent Office server")
    parser.add_argument("--config", default=os.environ.get("AGENT_OFFICE_CONFIG") or str(default_config_path()))
    args = parser.parse_args()
    config_path = Path(args.config)
    if not config_path.is_file():
        print(f"Config not found: {config_path}. Run the office-setup skill in Claude Code first.", file=sys.stderr)
        sys.exit(1)
    CONFIG = Config(config_path)
    ledger.update(load_ledger())
    threading.Thread(target=poller, daemon=True).start()
    if CONFIG.plan_usage:
        plan_usage.start()
    server = ThreadingHTTPServer(("127.0.0.1", CONFIG.port), Handler)
    print(f"Agent Office at http://127.0.0.1:{CONFIG.port}  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
