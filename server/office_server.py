#!/usr/bin/env python3
import argparse
import bisect
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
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


# Used when the config has stages but no rule for a signal, so nobody has to edit config.json to get it.
# Each rule lists the usual desk keys for that kind of work; the first one the config has wins.
DEFAULT_SIGNALS = (
    (r"^task:(plan|planejar)\b", ("planejar", "plan", "architect")),
    (r"^@browser$|^task:(qa\b|(test|testar|validar)\b.*\b(browser|navegador)\b)", ("qa", "test")),
    (r"^task:(review|revis|audit|verif)", ("revisar", "review", "audit")),
    (r"^@git$|^task:(ship|open|abrir)\b.*\bpr\b", ("enviar", "ship", "git")),
    (r"^@edit$|^task:(implement|build|fix|corrigir|construir)", ("construir", "build", "implement")),
)


class Config:
    def __init__(self, path):
        self.path = Path(path)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.raw = raw
        self.workspace = Path(os.path.expanduser(raw["workspace"])).resolve()
        self.office_dir = expand(raw.get("officeDir", ".office"), self.workspace)
        self.events_file = self.office_dir / "events.jsonl"
        self.usage_file = self.office_dir / "usage.jsonl"
        self.history_file = self.office_dir / "events-history.jsonl"
        self.history_days = int(raw.get("eventsHistoryDays", 30))
        self.events_limit = int(raw.get("eventsLimit", 1500))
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
        self.role_prefixes = sorted(
            [(prefix, role["key"]) for role in self.roles for prefix in [role["key"], *(role.get("aliases") or [])]],
            key=lambda pair: len(pair[0]), reverse=True,
        )
        self.stages = [{"role": r["role"], "match": re.compile(r["match"], re.IGNORECASE)} for r in raw.get("stages", [])]
        self.stage_hours = float(raw.get("stageHours", 6))
        rules = [raw.get("stages", []), DEFAULT_SIGNALS if raw.get("stages") else []]
        self.stages_digest = hashlib.md5(json.dumps(rules, sort_keys=True).encode()).hexdigest()[:8]
        self.orchestrator = raw.get("orchestrator", {})
        self.insights = raw.get("insights") or {}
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
            "insights": {k: self.insights.get(k) for k in ("label", "initials", "avatar")},
        }


CONFIG = None
state_lock = threading.Lock()
current = {"sessions": [], "orchestrators": [], "live": [], "tasks": [], "events": [], "updatedAt": 0,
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
    for prefix, role in CONFIG.role_prefixes:
        if name.startswith(prefix + "-"):
            return role
    return None


def prefix_of(name, role):
    for prefix, key in CONFIG.role_prefixes:
        if key == role and name.startswith(prefix + "-"):
            return prefix
    return None


def canonical_role(agent):
    for prefix, key in CONFIG.role_prefixes:
        if prefix == agent:
            return key
    return agent


def session_status(raw):
    return raw.get("state") or raw.get("status") or "unknown"


def skill_matches(name):
    return name == CONFIG.orchestrator_skill or name.endswith(":" + CONFIG.orchestrator_skill)


LABEL_KEYS = ("file_path", "command", "pattern", "description", "skill", "url", "query", "prompt")


def shorten(text, limit=90):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def tool_label(name, tool_input):
    for key in LABEL_KEYS:
        if tool_input.get(key):
            return shorten(f"{name}: {tool_input[key]}")
    return shorten(name or "")

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
ACTION_TEXT = {
    "pt": {"edit": "Editando", "read": "Lendo", "search": "Buscando no código", "run": "Rodando um comando",
           "agent": "Subagente:", "skill": "Skill", "web": "Pesquisando na web", "call": "Chamando", "tasks": "Atualizando tarefas"},
    "en": {"edit": "Editing", "read": "Reading", "search": "Searching the code", "run": "Running a command",
           "agent": "Subagent:", "skill": "Skill", "web": "Searching the web", "call": "Calling", "tasks": "Updating tasks"},
}


def describe_action(block):
    """Short, safe label for a tool call: file basenames and human descriptions only, never command text."""
    words = ACTION_TEXT["pt" if CONFIG.language.startswith("pt") else "en"]
    name = block.get("name") or ""
    data = block.get("input") or {}
    target = os.path.basename(str(data.get("file_path") or data.get("notebook_path") or ""))
    if name in EDIT_TOOLS:
        return f"{words['edit']} {target}".strip()
    if name == "Read":
        return f"{words['read']} {target}".strip()
    if name in ("Grep", "Glob"):
        return words["search"]
    if name == "Bash":
        return str(data.get("description") or words["run"])[:90]
    if name in ("Agent", "Task"):
        return f"{words['agent']} {str(data.get('description') or data.get('subagent_type') or '')[:80]}".strip()
    if name == "Skill":
        return f"{words['skill']} {data.get('skill', '')}".strip()
    if name in ("WebFetch", "WebSearch"):
        return words["web"]
    if name.startswith("mcp__"):
        return f"{words['call']} {name.split('__')[-1]}"
    if name.startswith("Task") or name == "TodoWrite":
        return words["tasks"]
    return name


BROWSER_TOOL = re.compile(r"claude[-_]in[-_]chrome|claude_browser|playwright|chrome[-_]?devtools", re.IGNORECASE)
COMMAND_START = r"(?:^|&&|\|\||;)\s*"
GIT_COMMAND = re.compile(COMMAND_START + r"(?:git\s+(?:-C\s+\S+\s+)?(?:commit|push)\b|gh\s+pr\s+create\b)", re.MULTILINE)
HEADLESS_COMMAND = re.compile(COMMAND_START + r"(?:npx\s+)?playwright\s+(?:test|screenshot)\b|\s--headless\b", re.MULTILINE)
SOURCE_FILE = r"[\w./@-]+\.(?:tsx?|jsx?|mjs|py|css|scss|html|sql|vue|go|rs|tf|sh)\b"
# shell writes into source files; temp files, variables (scratch dirs) and /dev are not construction
SHELL_WRITE = re.compile(r"(?<![\d&<=-])>>?[ \t]*[\"']?(?!/tmp/|/dev/|\$)" + SOURCE_FILE
                         + r"|\bsed[ \t]+-i\b[^\n|;&]*\.(?:tsx?|jsx?|py|css|scss|html|sql)\b"
                         + "|" + COMMAND_START + r"git[ \t]+apply\b", re.MULTILINE)
SCRIPT_WRITE = re.compile(r"\.write_text\(|\bopen\([^)\n]*,[ \t]*[\"'][wa]")
QUOTED_SOURCE = re.compile(r"[\"'](?!/tmp/)(?=[\w.@-]*/)" + SOURCE_FILE + r"[\"']")
HEREDOC = re.compile(r"(<<-?[ \t]*[\"']?(\w+)[\"']?[^\n]*)\n.*?^[ \t]*\2[ \t]*$", re.DOTALL | re.MULTILINE)


def bash_label(command):
    """Stage signal of a shell command, or "" when it says nothing about the stage."""
    shell = HEREDOC.sub(r"\1", command)  # heredoc bodies are data, not commands
    if GIT_COMMAND.search(shell):
        return "@git"
    if HEADLESS_COMMAND.search(shell):
        return "@browser"
    scripted = SCRIPT_WRITE.search(command) and QUOTED_SOURCE.search(command)
    return "@edit" if scripted or SHELL_WRITE.search(shell) else ""


def stage_label(tool, tool_input):
    """What a tool call says about the current stage: a skill name, "@edit", "@browser" or "@git"."""
    if tool == "Skill":
        return str(tool_input.get("skill", ""))
    if tool in EDIT_TOOLS:
        return "@edit"
    if tool == "Bash":
        return bash_label(str(tool_input.get("command", "")))
    return "@browser" if BROWSER_TOOL.search(tool or "") else ""


def default_stage(label):
    for pattern, desks in DEFAULT_SIGNALS:
        if re.search(pattern, label, re.IGNORECASE):
            return next((desk for desk in desks if desk in CONFIG.role_keys), None)
    return None


def stage_for(label):
    """Map a stage label (skill name, "@..." signal, "agent:type" or "task:description") to a desk.
    Rules in the config win; DEFAULT_SIGNALS covers the signals they leave out."""
    for stage in CONFIG.stages:
        if stage["match"].search(label):
            return stage["role"]
    return default_stage(label) if CONFIG.stages else None


BURST_GAP_MS = 10 * 60 * 1000
MIN_BURST_MS = 30 * 1000


class TranscriptUsage:
    def __init__(self):
        self.stage_marks = {}
        self.current_stage = None
        self.message_stage = {}
        self.last_action = None
        self.last_action_at = 0
        self.stage_log = []
        self.bursts = []
        self.custom_title = None
        self.ai_title = None
        self.offset = 0
        self.by_message = {}
        self.last_context = 0
        self.model = None
        self.agent_setting = None
        self.agent_name = None
        self.ai_title = None
        self.loaded_orchestrator = False
        self.max_context = 0
        self.first_at = None
        self.last_at = None
        self.pending = {}
        self.last_label = None
        self.bash_calls = {}
        self.command_labels = {}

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
        if kind == "custom-title":
            self.custom_title = entry.get("customTitle") or self.custom_title
        elif kind == "ai-title":
            self.ai_title = entry.get("aiTitle") or self.ai_title
        elif kind in ("user", "assistant"):
            self.note_activity(codex_source.iso_ms(entry.get("timestamp")))
        if kind == "agent-setting":
            self.agent_setting = entry.get("agentSetting")
            return
        if kind == "user":
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        self.pending.pop(block.get("tool_use_id"), None)
                        self.name_command(block)
            if isinstance(content, str) and "<command-name>" in content:
                for name in re.findall(r"<command-name>/?([^<]+)</command-name>", content):
                    if skill_matches(name.strip()):
                        self.loaded_orchestrator = True
                    self.mark_stage(name.strip(), entry.get("timestamp"))
            return
        if kind != "assistant":
            return
        message = entry.get("message") or {}
        self.track_activity(message.get("content"))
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
            self.message_stage[message.get("id") or entry.get("uuid")] = self.current_stage
            self.last_context = counts[0] + counts[1] + counts[2]
            self.max_context = max(self.max_context, self.last_context)
            stamp = entry.get("timestamp")
            if stamp:
                self.first_at = self.first_at or stamp
                self.last_at = stamp
            self.model = message.get("model") or self.model
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool = block.get("name")
                self.last_action = describe_action(block)
                self.last_action_at = codex_source.iso_ms(entry.get("timestamp")) or self.last_action_at
                label = stage_label(tool, block.get("input") or {})
                if label:
                    self.mark_stage(label, entry.get("timestamp"))
        if not self.loaded_orchestrator:
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill" \
                        and skill_matches(str((block.get("input") or {}).get("skill", ""))):
                    self.loaded_orchestrator = True
                    break

    def name_command(self, result):
        """Tie a background task id to the description of the Bash call that started it."""
        description = self.bash_calls.pop(result.get("tool_use_id"), None)
        if description is None:
            return
        started = BACKGROUND_ID.search(json.dumps(result.get("content")))
        if started:
            self.command_labels[started.group(1)] = description

    def track_activity(self, content):
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                self.pending[block.get("id")] = {"name": block.get("name"), "input": block.get("input") or {}}
                if block.get("name") == "Bash":
                    self.bash_calls[block.get("id")] = str((block.get("input") or {}).get("description") or "")
                self.last_label = tool_label(block.get("name"), block.get("input") or {})
            elif block.get("type") == "text" and (block.get("text") or "").strip():
                self.last_label = shorten(block["text"].strip().splitlines()[0])

    def waiting(self):
        for call in reversed(list(self.pending.values())):
            if call["name"] == "AskUserQuestion":
                questions = call["input"].get("questions") or []
                first = questions[0] if questions and isinstance(questions[0], dict) else {}
                options = [shorten(str(o.get("label", "")), 60) for o in first.get("options") or [] if isinstance(o, dict)]
                return {"tool": call["name"], "question": shorten(str(first.get("question", "")), 240), "options": options}
        if self.pending:
            call = list(self.pending.values())[-1]
            return {"tool": call["name"], "question": tool_label(call["name"], call["input"]), "options": []}
        return None
    def note_activity(self, at):
        if not at:
            return
        if self.bursts and at - self.bursts[-1][1] <= BURST_GAP_MS:
            self.bursts[-1][1] = max(self.bursts[-1][1], at)
        else:
            self.bursts.append([at, at])

    def mark_stage(self, label, stamp):
        stage = stage_for(label) if CONFIG.stages else None
        at = codex_source.iso_ms(stamp)
        if stage and at:
            self.current_stage = stage
            self.stage_marks[stage] = max(self.stage_marks.get(stage, 0), at)
            if not self.stage_log or self.stage_log[-1][1] != stage:
                self.stage_log.append((at, stage))

    def title(self):
        return self.custom_title or self.agent_name or self.ai_title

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


agent_stage_cache = {}


MAIN_THREAD = "main"


def agent_kind(sub_path):
    """The subagent type recorded next to its transcript, or None."""
    meta = sub_path.with_name(sub_path.stem + ".meta.json")
    try:
        return json.loads(read_text(meta)).get("agentType")
    except (ValueError, AttributeError):
        return None


def add_agent(agents, kind, sums):
    slot = agents.setdefault(kind, {"weighted": 0, "runs": 0})
    slot["weighted"] += weighted_tokens(sums[0], sums[1] - sums[4], sums[4], sums[2], sums[3])
    slot["runs"] += 1


def transcript_agents(path, subs):
    """Where a recorded session's tokens went, read from its transcripts: the main conversation and each
    subagent type. It parses with its own trackers, so it never shares state with the monitor thread."""
    agents = {}
    try:
        for transcript in [path, *subs]:
            tracker = TranscriptUsage()
            tracker.feed(transcript)
            kind = MAIN_THREAD if transcript == path else agent_kind(transcript) or "subagent"
            add_agent(agents, kind, tracker.totals())
    except OSError:
        return None
    return agents


# Reading the transcripts of old sessions takes minutes, so it happens in one background thread and the
# result is saved: requests never wait for it, and it survives restarts and the cleanup of transcripts.
split_lock = threading.Lock()
split_state = {"known": None, "queue": {}, "running": False, "done": 0}


def known_splits():
    if split_state["known"] is None:
        try:
            split_state["known"] = json.loads(read_text(CONFIG.office_dir / "agents.json"))
        except (ValueError, OSError):
            split_state["known"] = {}
    return split_state["known"]


def save_splits():
    CONFIG.office_dir.mkdir(parents=True, exist_ok=True)
    target = CONFIG.office_dir / "agents.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(known_splits())), encoding="utf-8")
    temp.replace(target)


def compute_splits():
    try:
        while True:
            with split_lock:
                if not split_state["queue"]:
                    break
                session_id, (path, subs, stamp) = split_state["queue"].popitem()
            try:
                agents = transcript_agents(path, subs)
                if agents:
                    known_splits()[session_id] = {"stamp": stamp, "agents": agents}
                    split_state["done"] += 1
                    if split_state["done"] % 10 == 0:
                        save_splits()
            except Exception as error:  # one unreadable transcript must not stop the others
                print(f"agent split failed for {session_id}: {error}", file=sys.stderr)
            time.sleep(0.02)
        save_splits()
    finally:
        with split_lock:
            split_state["running"] = False


def session_split(session_id, path):
    """The saved split of a session. A missing or outdated one is queued and arrives on a later request."""
    known = known_splits().get(session_id)
    if path is not None:
        try:
            subs = sorted(path.with_suffix("").glob("subagents/*.jsonl"))
            stamp = [path.stat().st_mtime, len(subs)]
        except OSError:
            return known and known["agents"]
        if not known or known["stamp"] != stamp:
            with split_lock:
                split_state["queue"][session_id] = (path, subs, stamp)
                if not split_state["running"]:
                    split_state["running"] = True
                    threading.Thread(target=compute_splits, daemon=True).start()
    return known and known["agents"]


def agent_stage(sub_path):
    """Stage implied by a subagent's type (a verifier is review work) or, for generic types, by the
    description of the task it was given. None when neither says."""
    if sub_path in agent_stage_cache:
        return agent_stage_cache[sub_path]
    kind = agent_kind(sub_path)
    if not kind:
        return None
    task = str(subagent_meta(sub_path).get("description") or "")
    agent_stage_cache[sub_path] = stage_for("agent:" + kind) or stage_for("task:" + task)
    return agent_stage_cache[sub_path]


def stage_breakdown(path, main):
    """Split a session's tokens by gstack stage: the main thread by the stage active when each message was
    sent, each subagent by the stage active when it started. What happens before any stage is "orchestrator"."""
    sums = {}

    def add(stage, counts):
        bucket = sums.setdefault(stage or "orchestrator", [0, 0, 0, 0, 0])
        for i, value in enumerate(counts):
            bucket[i] += value

    for message_id, counts in main.by_message.items():
        add(main.message_stage.get(message_id), counts)
    log = sorted(main.stage_log)
    times = [at for at, _ in log]
    sub_dir = path.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for sub_path in sub_dir.glob("*.jsonl"):
            sub = usage_of(sub_path)
            index = bisect.bisect_right(times, codex_source.iso_ms(sub.first_at) or 0)
            stage = agent_stage(sub_path) or (log[index - 1][1] if index else None)
            for counts in sub.by_message.values():
                add(stage, counts)
    return {
        stage: {"input": c[0], "cacheWrite": c[1], "cacheRead": c[2], "output": c[3],
                "weighted": weighted_tokens(c[0], c[1] - c[4], c[4], c[2], c[3])}
        for stage, c in sums.items()
    }


def session_tokens(path):
    main = usage_of(path)
    sums = main.totals()
    subagents = 0
    agents = {}
    add_agent(agents, MAIN_THREAD, sums)
    sub_dir = path.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for sub_path in sub_dir.glob("*.jsonl"):
            subagents += 1
            totals = usage_of(sub_path).totals()
            add_agent(agents, agent_kind(sub_path) or "subagent", totals)
            for i, value in enumerate(totals):
                sums[i] += value
    return {
        "agents": agents,
        "input": sums[0], "cacheWrite": sums[1], "cacheRead": sums[2], "output": sums[3],
        "total": sum(sums[:4]), "weighted": weighted_tokens(sums[0], sums[1] - sums[4], sums[4], sums[2], sums[3]),
        "context": main.last_context, "model": main.model, "subagents": subagents,
        "maxContext": main.max_context, "turns": len(main.by_message),
        "firstAt": main.first_at, "lastAt": main.last_at,
        "stages": stage_breakdown(path, main) if CONFIG.stages else None,
    }


def stage_marks_of(path):
    marks = dict(usage_of(path).stage_marks)
    sub_dir = path.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for sub_path in sub_dir.glob("*.jsonl"):
            sub = usage_of(sub_path)
            for stage, at in sub.stage_marks.items():
                marks[stage] = max(marks.get(stage, 0), at)
            typed = agent_stage(sub_path)
            if typed and sub.bursts:
                marks[typed] = max(marks.get(typed, 0), sub.bursts[-1][1])
    return marks


def last_action_of(path):
    best = (usage_of(path).last_action_at, usage_of(path).last_action)
    sub_dir = path.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for sub_path in sub_dir.glob("*.jsonl"):
            tracker = usage_of(sub_path)
            if tracker.last_action and tracker.last_action_at > best[0]:
                best = (tracker.last_action_at, tracker.last_action)
    return best[1]


LIVE_SUBAGENT_SECONDS = 45


def subagent_meta(sub_path):
    try:
        return json.loads(read_text(sub_path.with_name(sub_path.stem + ".meta.json")))
    except (ValueError, AttributeError):
        return {}


def live_subagents(path, parent):
    """Subagents whose transcript is still being written: they run in the background, so the parent
    session can look idle while they work."""
    sub_dir = path.with_suffix("") / "subagents"
    if not sub_dir.is_dir():
        return []
    now = time.time()
    out = []
    for sub_path in sub_dir.glob("agent-*.jsonl"):
        try:
            if now - sub_path.stat().st_mtime > LIVE_SUBAGENT_SECONDS:
                continue
        except OSError:
            continue
        meta = subagent_meta(sub_path)
        tracker = usage_of(sub_path)
        out.append({
            "kind": "subagent", "name": meta.get("agentType") or "subagent", "parent": parent,
            "doing": tracker.last_action or meta.get("description") or "",
            "at": codex_source.iso_ms(tracker.first_at) or 0, "stage": agent_stage(sub_path) or tracker.current_stage,
        })
    return out


def stage_sessions(entry, path):
    """One synthetic desk session per gstack stage an orchestrator session touched recently."""
    if not CONFIG.stages or path is None:
        return []
    cutoff = (time.time() - CONFIG.stage_hours * 3600) * 1000
    marks = {stage: at for stage, at in stage_marks_of(path).items() if at >= cutoff}
    if not marks:
        return []
    current_stage = max(marks, key=marks.get)
    # a background subagent keeps its desk working even while the main session waits for it
    running = {a["stage"]: a["doing"] for a in live_subagents(path, entry["name"]) if a["stage"]}
    out = []
    for stage, at in marks.items():
        live = stage == current_stage or stage in running
        busy = stage in running or (live and entry["busy"])
        status = "working" if busy else "idle" if live else "done"
        out.append({
            "id": f"{entry['id']}:{stage}", "name": f"{stage}-{entry['name']}", "role": stage, "status": status,
            "busy": busy, "startedAt": at, "tokens": None, "provider": "stage",
            "effort": None, "lastActiveAt": at, "doing": running.get(stage) or (entry.get("doing") if live else None),
            "turnStartedAt": at if busy else None,
        })
    return out


def role_effort(role):
    definition = agent_definition(role)
    return front_matter_field(read_text(definition), "effort") or None if definition else None


BACKGROUND_ID = re.compile(r"background (?:with ID: |\(ID: )(\w+)")
TASK_OUTPUT = re.compile(r"/claude-\d+/[^/]+/([0-9a-f-]{36})/tasks/(\w+)\.output$")
FOLLOWER = re.compile(r"\btail\s+(?:\S+\s+)*-\w*[fF]\b|\blogs\s+(?:\S+\s+)*(?:-f|--follow)\b|--watch\b")
MAX_WAIT_SECONDS = 2 * 3600
PROC = Path("/proc")


def held_outputs():
    """{(session id, task id): pids} for every background task output a live process still writes to."""
    held = {}
    for proc in PROC.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            match = TASK_OUTPUT.search(os.readlink(proc / "fd" / "1"))
        except OSError:
            continue
        if match:
            held.setdefault(match.groups(), []).append(proc)
    return held


def listening_sockets():
    inodes = set()
    for table in ("net/tcp", "net/tcp6"):
        for row in read_text(PROC / table).splitlines()[1:]:
            columns = row.split()
            if columns[3] == "0A":
                inodes.add(f"socket:[{columns[9]}]")
    return inodes


def is_endless(proc, listening):
    """A server or a log follower never finishes, so nobody is waiting for it."""
    try:
        command = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        sockets = {os.readlink(fd) for fd in (proc / "fd").iterdir()}
    except OSError:
        return False
    return bool(FOLLOWER.search(command) or sockets & listening)


def started_at(proc):
    try:
        return proc.stat().st_mtime
    except OSError:
        return time.time()


def waiting_commands():
    """{session id: [(task id, started ms)]} for background commands that are still expected to finish."""
    if not PROC.is_dir():
        return {}
    listening = listening_sockets()
    waiting = {}
    for (session_id, task_id), procs in held_outputs().items():
        since = min(started_at(proc) for proc in procs)
        if time.time() - since > MAX_WAIT_SECONDS or any(is_endless(proc, listening) for proc in procs):
            continue
        waiting.setdefault(session_id, []).append((task_id, since * 1000))
    return waiting


def command_wait(tracker, name, commands):
    """The live entry of an idle session that waits on background commands."""
    task_id, since = min(commands, key=lambda command: command[1])
    label = tracker.command_labels.get(task_id) or "Bash"
    more = f" (+{len(commands) - 1})" if len(commands) > 1 else ""
    return {"kind": "command", "name": tracker.title() or name, "parent": "", "doing": label + more,
            "at": since, "stage": tracker.current_stage}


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
    stage_inputs = []
    live = []
    commands = waiting_commands()
    for item in raw:
        name = item.get("name") or ""
        role = role_of(name)
        path = None
        try:
            path = find_transcript(item)
        except OSError:
            path = None
        tokens = session_tokens(path) if (path and CONFIG.tokens) else None
        tracker = usage_of(path) if path else None
        entry = {
            "id": item.get("id") or item.get("sessionId"),
            "name": name,
            "task": task_of(name, role),
            "status": session_status(item),
            "busy": item.get("status") == "busy",
            "startedAt": item.get("startedAt"),
            "tokens": tokens,
            "transcriptId": path.stem if path else None,
            "effort": role_effort(role) if role else None,
            "activity": tracker.last_label if tracker else None,
            "waiting": tracker.waiting() if tracker else None,
        }
        if path:
            live += live_subagents(path, name)
            if item.get("status") != "busy" and path.stem in commands:
                live.append(command_wait(tracker, name, commands[path.stem]))
        if item.get("kind") == "background" and role is not None:
            sessions.append({**entry, "role": role})
        elif path and usage_of(path).is_orchestrator():
            entry["doing"] = last_action_of(path) if entry["busy"] else None
            orchestrators.append({**entry, "role": "orchestrator"})
            stage_inputs.append((entry, path))
        elif path and entry["busy"]:
            live.append({"kind": "session", "name": name, "parent": "", "doing": last_action_of(path) or "",
                         "at": entry["startedAt"] or 0, "stage": None})
    for entry, path in stage_inputs:
        sessions += stage_sessions(entry, path)
    if CONFIG.codex.get("enabled"):
        extra = codex_source.read_codex(CONFIG.codex)
        sessions += [s for s in extra["sessions"] if s["role"] in CONFIG.role_keys]
        orchestrators += extra["orchestrators"]
    return {"sessions": sessions, "orchestrators": orchestrators, "live": live}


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


INSIGHTS_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


INSIGHT_REF = re.compile(r"(\d{4}-\d{2}-\d{2})#(\d+)")


def insights_applied():
    applied = {}
    if not CONFIG.office_dir.is_dir():
        return applied
    try:
        manual = json.loads(read_text(CONFIG.office_dir / "_insights" / "applied.json") or "{}")
    except ValueError:
        manual = {}
    for date, numbers in manual.items():
        for number, note in numbers.items():
            applied.setdefault(date, {}).setdefault(str(number), []).append({"file": note, "role": "manual"})
    for task_dir in sorted(CONFIG.office_dir.iterdir()):
        if not task_dir.is_dir() or task_dir.name.startswith("_"):
            continue
        for file in sorted(task_dir.glob("*.md")):
            meta = parse_front_matter(read_text(file))
            if meta.get("status") != "done" or not meta.get("insight"):
                continue
            for date, number in INSIGHT_REF.findall(meta["insight"]):
                applied.setdefault(date, {}).setdefault(number, []).append(
                    {"file": f"{task_dir.name}/{file.name}", "role": meta.get("role", file.stem.split("-")[0])})
    return applied


def insights_report(date=None):
    folder = CONFIG.office_dir / "_insights"
    files = sorted((f for f in folder.glob("*.md") if INSIGHTS_DATE.match(f.stem)), key=lambda f: f.stem, reverse=True) if folder.is_dir() else []
    dates = [f.stem for f in files]
    chosen = next((f for f in files if f.stem == date), None) if date else (files[0] if files else None)
    if chosen is None:
        return {"date": None, "dates": dates, "markdown": "", "mtime": None, "applied": {}}
    return {"date": chosen.stem, "dates": dates, "markdown": read_text(chosen), "mtime": chosen.stat().st_mtime * 1000,
            "applied": insights_applied().get(chosen.stem, {})}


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
    prefix = prefix_of(name, role) if role not in (None, "orchestrator") else None
    if prefix is None:
        return None
    return name[len(prefix) + 1:]


def usage_record(session_id, name, role, tokens, effort, source):
    return {
        "at": time.time() * 1000, "source": source, "sessionId": session_id, "name": name, "role": role,
        "task": task_of(name, role), "model": tokens.get("model"), "effort": effort,
        "startedAt": tokens.get("firstAt"), "endedAt": tokens.get("lastAt"), "turns": tokens.get("turns"),
        "input": tokens["input"], "cacheWrite": tokens["cacheWrite"], "cacheRead": tokens["cacheRead"],
        "output": tokens["output"], "weighted": tokens["weighted"], "maxContext": tokens.get("maxContext"),
        "subagents": tokens["subagents"], "agents": tokens.get("agents"), "stages": tokens.get("stages"),
        "stagesVer": CONFIG.stages_digest if tokens.get("stages") else None,
    }


ledger_source = {}
ledger_staged = set()


def load_ledger():
    recorded = {}
    for line in read_text(CONFIG.usage_file).splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        recorded[record.get("sessionId")] = record.get("weighted")
        ledger_source[record.get("sessionId")] = record.get("source")
        if record.get("stages") and record.get("stagesVer") == CONFIG.stages_digest:
            ledger_staged.add(record.get("sessionId"))
        else:
            ledger_staged.discard(record.get("sessionId"))
    return recorded


USAGE_WINDOW_DAYS = 30
USAGE_MAX_DAYS = 366
USAGE_TASKS_SENT = 300
USAGE_POINTS_SENT = 500
# upper limits of the distribution charts: context in tokens, size in weighted tokens, duration in minutes
USAGE_BUCKETS = {"context": (50_000, 100_000, 150_000, 200_000, 300_000),
                 "size": (1_000_000, 5_000_000, 20_000_000, 50_000_000),
                 "duration": (15, 60, 180, 480, 1440)}
usage_cache = {"key": None, "data": None}


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def usage_range(start, end, today):
    """Resolve the requested period: dates as YYYY-MM-DD, default the last 30 days, at most a year, never in the future."""
    def parse(value):
        try:
            return datetime.strptime(value, "%Y-%m-%d").date() if value and INSIGHTS_DATE.match(value) else None
        except ValueError:
            return None
    last = min(parse(end) or today, today)
    first = parse(start) or last - timedelta(days=USAGE_WINDOW_DAYS - 1)
    if first > last:
        first = last
    return max(first, last - timedelta(days=USAGE_MAX_DAYS - 1)), last


def usage_summary(start=None, end=None):
    try:
        mtime = CONFIG.usage_file.stat().st_mtime
    except OSError:
        mtime = None
    today = datetime.now().astimezone().date()
    first, last = usage_range(start, end, today)
    key = (mtime, today, first, last, split_state["done"])
    if usage_cache["key"] == key:
        return usage_cache["data"]
    latest = {}
    if mtime is not None:
        for line in read_text(CONFIG.usage_file).splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            latest[record.get("sessionId")] = record
    days = {}
    for offset in range((last - first).days, -1, -1):
        day = (last - timedelta(days=offset)).isoformat()
        days[day] = {"date": day, "total": 0, "roles": {}, "models": {}, "sessions": 0, "subagents": 0, "turns": 0, "roleSessions": {}, "modelSessions": {},
                     "promptTokens": 0, "cacheRead": 0}
    totals = {"today": 0, "week": 0, "month": 0}
    counts = {"today": 0, "week": 0, "month": 0}
    tasks, models = {}, {}
    composition = {"input": 0, "cacheWrite": 0, "cacheRead": 0, "output": 0}
    raw = {"input": 0, "cacheWrite": 0, "cacheRead": 0, "output": 0}
    sessions = 0
    seen_roles = set()
    points, starts = [], {}
    agents, agent_sessions = {}, 0
    transcripts = {path.stem: path for folder in project_folders() for path in folder.glob("*.jsonl")}
    histograms = {name: [{"sessions": 0, "weighted": 0} for _ in range(len(limits) + 1)] for name, limits in USAGE_BUCKETS.items()}
    for record in latest.values():
        when = parse_time(record.get("endedAt") or record.get("startedAt"))
        if when is None:
            continue
        age = (today - when.date()).days
        weighted = record.get("weighted") or 0
        if age == 0:
            totals["today"] += weighted
            counts["today"] += 1
        if 0 <= age <= 6:
            totals["week"] += weighted
            counts["week"] += 1
        if not first <= when.date() <= last:
            continue
        role = record.get("role") or "?"
        parts = record.get("stages") if role == "orchestrator" else None
        shares = {stage: part.get("weighted") or 0 for stage, part in parts.items()} if parts else {role: weighted}
        seen_roles.update(shares)
        sessions += 1
        counts["month"] += 1
        day = days[when.date().isoformat()]
        day["total"] += weighted
        for share_role, share in shares.items():
            day["roles"][share_role] = day["roles"].get(share_role, 0) + share
        totals["month"] += weighted
        task = tasks.setdefault(record.get("task") or record.get("name") or "?",
                                {"weighted": 0, "sessions": 0, "roles": {}, "roleSessions": {}, "lastAt": None})
        task["weighted"] += weighted
        task["sessions"] += 1
        for share_role, share in shares.items():
            task["roles"][share_role] = task["roles"].get(share_role, 0) + share
        stamp = when.isoformat()
        task["lastAt"] = max(task["lastAt"] or stamp, stamp)
        model = record.get("model") or "?"
        models[model] = models.get(model, 0) + weighted
        day["models"][model] = day["models"].get(model, 0) + weighted
        day["modelSessions"][model] = day["modelSessions"].get(model, 0) + 1
        # a session is counted once, under the role that used most of it
        main_role = max(shares, key=shares.get)
        day["roleSessions"][main_role] = day["roleSessions"].get(main_role, 0) + 1
        task["roleSessions"][main_role] = task["roleSessions"].get(main_role, 0) + 1
        day["sessions"] += 1
        day["turns"] += record.get("turns") or 0
        day["subagents"] += record.get("subagents") or 0
        day["cacheRead"] += record.get("cacheRead") or 0
        day["promptTokens"] += sum(record.get(k) or 0 for k in ("input", "cacheWrite", "cacheRead"))
        began = parse_time(record.get("startedAt")) or when
        slot = starts.setdefault((began.weekday(), began.hour), [0, 0])
        slot[0] += 1
        slot[1] += weighted
        split = record.get("agents") or session_split(record.get("sessionId"), transcripts.get(record.get("sessionId")))
        if split:
            agent_sessions += 1
            for kind, part in split.items():
                slot = agents.setdefault(kind, {"weighted": 0, "runs": 0})
                slot["weighted"] += part.get("weighted") or 0
                slot["runs"] += part.get("runs") or 0
        ended = parse_time(record.get("endedAt")) or when
        measures = {"context": record.get("maxContext") or 0, "size": weighted,
                    "duration": max(0, (ended - began).total_seconds() / 60)}
        for name, value in measures.items():
            if value or name != "context":
                bucket = histograms[name][sum(value >= limit for limit in USAGE_BUCKETS[name])]
                bucket["sessions"] += 1
                bucket["weighted"] += weighted
        points.append({"name": record.get("name") or "?", "role": role, "date": when.date().isoformat(),
                       "turns": record.get("turns") or 0, "weighted": weighted})
        fresh = record.get("input") or 0
        output = record.get("output") or 0
        cache_read = record.get("cacheRead") or 0
        cache_write = record.get("cacheWrite") or 0
        for name, value in (("input", fresh), ("cacheWrite", cache_write), ("cacheRead", cache_read), ("output", output)):
            raw[name] += value
        composition["input"] += fresh
        composition["output"] += output * OUTPUT_WEIGHT
        composition["cacheRead"] += cache_read * CACHE_READ_WEIGHT
        composition["cacheWrite"] += max(0, weighted - fresh - output * OUTPUT_WEIGHT - cache_read * CACHE_READ_WEIGHT)
    orchestrator = tasks.pop("orchestrator", None)
    top = sorted(({"task": name, **info} for name, info in tasks.items()), key=lambda t: t["weighted"], reverse=True)
    data = {
        "windowDays": (last - first).days + 1, "range": {"from": first.isoformat(), "to": last.isoformat()},
        "isDefaultRange": (last, (last - first).days + 1) == (today, USAGE_WINDOW_DAYS), "sessions": sessions, "totals": totals, "sessionCounts": counts,
        "days": list(days.values()), "tasks": top[:USAGE_TASKS_SENT], "taskCount": len(tasks),
        "histograms": histograms, "agents": agents, "agentSessions": agent_sessions, "agentsPending": agent_sessions < sessions and (bool(split_state["queue"]) or split_state["running"]),
        "points": sorted(points, key=lambda p: p["weighted"], reverse=True)[:USAGE_POINTS_SENT],
        "starts": [{"weekday": d, "hour": h, "sessions": v[0], "weighted": v[1]} for (d, h), v in sorted(starts.items())],
        "orchestrator": orchestrator["weighted"] if orchestrator else 0,
        "models": models, "modelList": sorted({r.get("model") or "?" for r in latest.values()}), "composition": {k: round(v) for k, v in composition.items()}, "raw": raw,
        "roles": [*CONFIG.role_keys, "orchestrator", *sorted(seen_roles - set(CONFIG.role_keys) - {"orchestrator"})],
    }
    usage_cache["key"], usage_cache["data"] = None if data["agentsPending"] else key, data
    return data


def append_usage(record):
    CONFIG.office_dir.mkdir(parents=True, exist_ok=True)
    with CONFIG.usage_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    ledger[record["sessionId"]] = record["weighted"]
    ledger_source[record["sessionId"]] = record.get("source")
    if record.get("stages") and record.get("stagesVer") == CONFIG.stages_digest:
        ledger_staged.add(record["sessionId"])


def record_finished_usage(sessions, orchestrators):
    for session in [*sessions, *orchestrators]:
        tokens = session.get("tokens")
        transcript_id = session.get("transcriptId")
        if session.get("provider", "claude") != "claude" or not tokens or not transcript_id or is_active(session):
            continue
        if ledger.get(transcript_id) == tokens["weighted"]:
            continue
        append_usage(usage_record(transcript_id, session["name"], session["role"], tokens, session.get("effort"), "live"))


MANUAL_ROLE = "manual"
SWEEP_EVERY_SECONDS = 300
SWEEP_IDLE_SECONDS = 600
sweep_seen = {}


def project_folders():
    if not PROJECTS_DIR.is_dir():
        return []
    return [folder for folder in PROJECTS_DIR.glob(project_dir(None).name + "*") if folder.is_dir()]


def untracked_name(tracker, role, session_id):
    if role == MANUAL_ROLE:
        return f"{MANUAL_ROLE} \u00b7 {tracker.ai_title or tracker.agent_name or session_id[:8]}"
    return tracker.agent_name or role


def sweep_usage(days, idle_seconds=0, source="sweep"):
    now = time.time()
    since = now - days * 86400
    for folder in project_folders():
        for path in folder.glob("*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < since or now - mtime < idle_seconds or sweep_seen.get(path) == mtime:
                continue
            sweep_seen[path] = mtime
            session_id = path.stem
            tracker = usage_of(path)
            agent = tracker.agent_setting if tracker.agent_setting != "claude" else None
            role = "orchestrator" if tracker.is_orchestrator() else (canonical_role(agent) if agent else MANUAL_ROLE)
            needs_stages = role == "orchestrator" and bool(CONFIG.stages) and session_id not in ledger_staged
            if session_id in ledger and ledger_source.get(session_id) not in ("backfill", "sweep") and not needs_stages:
                continue
            tokens = session_tokens(path)
            if not tokens["weighted"] or (ledger.get(session_id) == tokens["weighted"] and not needs_stages):
                continue
            effort = role_effort(role) if role not in ("orchestrator", MANUAL_ROLE) else None
            append_usage(usage_record(session_id, untracked_name(tracker, role, session_id), role, tokens, effort, source))


def append_event(event):
    CONFIG.office_dir.mkdir(parents=True, exist_ok=True)
    with CONFIG.events_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def read_event_file(path, limit):
    if not path.exists():
        return []
    events = []
    for line in read_text(path).splitlines()[-limit:]:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def load_events(limit=None):
    limit = limit or CONFIG.events_limit
    events = read_event_file(CONFIG.history_file, limit) + read_event_file(CONFIG.events_file, limit)
    events.sort(key=lambda ev: ev.get("at") or 0)
    return events[-limit:]


def history_events(tracker, subagent_trackers, since, now):
    name = tracker.title() or "sessão"
    out = []
    for start, end in tracker.bursts:
        if end < since or end - start < MIN_BURST_MS:
            continue
        out.append({"at": start, "type": "status", "session": name, "role": "orchestrator", "from": "idle", "to": "working"})
        if end < now - BURST_GAP_MS:
            out.append({"at": end, "type": "status", "session": name, "role": "orchestrator", "from": "working", "to": "idle"})
    log = sorted([*tracker.stage_log, *[mark for sub in subagent_trackers for mark in sub.stage_log]])
    last = None
    for at, stage in log:
        if stage != last and at >= since:
            out.append({"at": at, "type": "dispatch", "session": f"{stage}-{name}", "role": stage})
        last = stage
    return out


def backfill_events(days):
    """Rebuild a history of orchestrator activity from Claude transcripts (regenerated on every start)."""
    now = time.time() * 1000
    since = now - days * 86400 * 1000
    events = []
    for path in PROJECTS_DIR.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime * 1000 < since:
                continue
        except OSError:
            continue
        tracker = usage_of(path)
        if not tracker.is_orchestrator():
            continue
        sub_dir = path.with_suffix("") / "subagents"
        subs = [usage_of(p) for p in sub_dir.glob("*.jsonl")] if sub_dir.is_dir() else []
        events += history_events(tracker, subs, since, now)
    live = read_event_file(CONFIG.events_file, CONFIG.events_limit * 4)
    near = {(ev.get("session"), ev.get("to") or ev.get("type")): [] for ev in live}
    for ev in live:
        near[(ev.get("session"), ev.get("to") or ev.get("type"))].append(ev.get("at") or 0)
    events = [ev for ev in events
              if not any(abs(at - ev["at"]) < 180000 for at in near.get((ev["session"], ev.get("to") or ev["type"]), []))]
    events.sort(key=lambda ev: ev["at"])
    CONFIG.office_dir.mkdir(parents=True, exist_ok=True)
    CONFIG.history_file.write_text("".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events), encoding="utf-8")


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


def live_as_agents(snapshot):
    """Busy sessions outside the funnel and running subagents also count as work for the activity clock.
    Sessions that only wait on a command do not."""
    return [{"status": "working", "busy": True, "turnStartedAt": a.get("at") or None}
            for a in snapshot.get("live", []) if a.get("kind") != "command"]


def tracked_agents(snapshot):
    """Sessions plus Codex root threads: a plain Codex chat (no subagents) still feeds timeline and timer."""
    roots = [o for o in snapshot["orchestrators"] if o.get("provider") == "codex"]
    claude_roots = [{**o, "status": "working" if o["busy"] else "idle"}
                    for o in snapshot["orchestrators"] if o.get("provider") != "codex"]
    return snapshot["sessions"] + roots + claude_roots


def poller():
    first_run = True
    if CONFIG.tokens:
        sweep_usage(CONFIG.usage_backfill_days, 0, "backfill")
    backfill_events(CONFIG.history_days)
    last_sweep = time.time()
    while True:
        snapshot = read_sessions()
        tasks = read_tasks()
        with state_lock:
            if snapshot is not None:
                agents = tracked_agents(snapshot)
                diff_and_record(agents, tasks, first_run)
                update_activity([a for a in agents if a.get("provider") != "stage"] + live_as_agents(snapshot), time.time() * 1000)
                current["sessions"] = snapshot["sessions"]
                current["orchestrators"] = snapshot["orchestrators"]
                current["live"] = snapshot.get("live", [])
                if CONFIG.tokens:
                    record_finished_usage(snapshot["sessions"], snapshot["orchestrators"])
                first_run = False
            current["tasks"] = tasks
            current["events"] = load_events()
            current["updatedAt"] = time.time() * 1000
        if CONFIG.tokens and time.time() - last_sweep >= SWEEP_EVERY_SECONDS:
            last_sweep = time.time()
            sweep_usage(CONFIG.usage_backfill_days, SWEEP_IDLE_SECONDS)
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
            current["live"] = snapshot.get("live", [])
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


def state_etag(payload):
    # Same tag while nothing visible changed: the clock fields below move on every poll, the UI extrapolates them locally.
    stable = {k: v for k, v in payload.items() if k != "updatedAt"}
    stable["activity"] = {k: v for k, v in (payload.get("activity") or {}).items() if k not in ("totalMs", "idleMs")}
    digest = hashlib.md5(json.dumps(stable, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return f'"state-{digest}"'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def send_body(self, status, body, content_type, etag=None):
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        data = body.encode("utf-8") if isinstance(body, str) else body
        packed = len(data) > 1024 and content_type.startswith(("text/", "application/json")) and "gzip" in self.headers.get("Accept-Encoding", "")
        if packed:
            data = gzip.compress(data, 4)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache" if etag else "no-store")
        if etag:
            self.send_header("ETag", etag)
        if packed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload, etag=None):
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_body(304, b"", "application/json", etag)
            return
        self.send_body(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8", etag)

    def not_found(self):
        self.send_body(404, "not found", "text/plain; charset=utf-8")

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/":
            stat = UI_FILE.stat()
            self.send_body(200, UI_FILE.read_bytes(), "text/html; charset=utf-8", f'"ui-{stat.st_mtime_ns}-{stat.st_size}"')
        elif url.path == "/api/config":
            self.send_json(CONFIG.public())
        elif url.path == "/api/state":
            with state_lock:
                payload = {**current, "roles": CONFIG.role_keys}
            if CONFIG.plan_usage:
                payload["planUsage"] = plan_usage.snapshot()
            self.send_json(payload, state_etag(payload))
        elif url.path == "/api/usage":
            self.send_json(usage_summary(query.get("from", [None])[0], query.get("to", [None])[0]))
        elif url.path == "/api/insights":
            self.send_json(insights_report(query.get("date", [None])[0]))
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
