#!/usr/bin/env python3
import argparse
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SERVER = PACKAGE_ROOT / "server" / "office_server.py"
DEFAULT_AGENTS_DIR = PACKAGE_ROOT / "templates" / "agents"
IS_WINDOWS = os.name == "nt"
DEFAULT_ROLES = ["implement", "pr-review", "git"]

TERMINALS = {
    "windows-terminal": {"bin": "wt", "command": ["wt", "-w", "0", "new-tab", "--title", "{title}", "-d", "{workspace}", "{claude}", "attach", "{session}"]},
    "cmd": {"bin": "cmd", "command": ["cmd", "/c", "start", "", "/d", "{workspace}", "{claude}", "attach", "{session}"]},
    "gnome-terminal": {"bin": "gnome-terminal", "command": ["gnome-terminal", "--title", "{title}", "--working-directory", "{workspace}", "--", "{claude}", "attach", "{session}"]},
    "konsole": {"bin": "konsole", "command": ["konsole", "--new-tab", "--workdir", "{workspace}", "-p", "tabtitle={title}", "-e", "{claude}", "attach", "{session}"]},
    "kitty": {"bin": "kitty", "command": ["kitty", "--title", "{title}", "--directory", "{workspace}", "{claude}", "attach", "{session}"]},
    "xterm": {"bin": "xterm", "command": ["xterm", "-T", "{title}", "-e", "{claude}", "attach", "{session}"]},
    "tmux": {"bin": "tmux", "command": ["tmux", "new-window", "-n", "{title}", "-c", "{workspace}", "{claude} attach {session}"]},
    "x-terminal-emulator": {"bin": "x-terminal-emulator", "command": ["x-terminal-emulator", "-e", "{claude}", "attach", "{session}"]},
}
TERMINAL_ORDER = ["windows-terminal", "cmd"] if IS_WINDOWS else ["gnome-terminal", "konsole", "kitty", "tmux", "xterm", "x-terminal-emulator"]

ARCHETYPES = ["planner", "investigator", "builder", "tester", "auditor", "explorer", "scribe", "judge", "sage"]
ARCHETYPE_HINTS = [
    ("judge", r"review|judge|approv"),
    ("scribe", r"\bgit\b|commit|release|deploy|changelog|\bpr\b|pull request|branch"),
    ("investigator", r"debug|investigat|triage|bug|incident|root cause|log"),
    ("tester", r"\btest|tdd|coverage|spec-test|unit"),
    ("auditor", r"audit|secur|lint|complian|check|vulnerab"),
    ("explorer", r"\bqa\b|e2e|manual|browser|explor|playwright|ui test"),
    ("planner", r"\bspec\b|plan|design|architect|requirement|prd|product"),
    ("builder", r"implement|develop|\bdev\b|code|build|engineer|refactor|fix"),
    ("sage", r"wiki|doc|knowledge|research|memory|learn|context"),
]
PERSONAS = {
    "pt-BR": {"leader": "Dona Pauta", "planner": "Ana Lise", "investigator": "Inês Peciona", "builder": "Zé Compila", "tester": "Assertina", "auditor": "Fiscalina", "explorer": "Clicléber", "scribe": "Commitildes", "judge": "Meritíssimo", "sage": "Vó Memória"},
    "en": {"leader": "Captain Agenda", "planner": "Ana Lyze", "investigator": "Ines Pect", "builder": "Joe Compile", "tester": "Asserta", "auditor": "Inspecta", "explorer": "Clicky", "scribe": "Commita", "judge": "Your Honor", "sage": "Granny Memory"},
}
ORCHESTRATOR_TITLE = {"pt-BR": "Orquestradora", "en": "Orchestrator"}
SPECIAL_TITLES = {"pr-review": "PR Review", "qa": "QA", "pr": "PR", "ci": "CI", "ui": "UI", "api": "API"}


def config_dir():
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "agent-office"


def config_path(args=None):
    explicit = getattr(args, "config", None) if args else None
    return Path(explicit or os.environ.get("AGENT_OFFICE_CONFIG") or config_dir() / "config.json")


def pid_path():
    return config_dir() / "server.pid"


def log_path():
    return config_dir() / "server.log"


def load_config(args):
    path = config_path(args)
    if not path.is_file():
        sys.exit(f"Config not found: {path}. Run the office-setup skill in Claude Code first.")
    return json.loads(path.read_text(encoding="utf-8"))


def front_matter(text):
    meta = {}
    if not text.startswith("---"):
        return meta
    end = text.find("\n---", 3)
    if end == -1:
        return meta
    lines = text[3:end].splitlines()
    for i, line in enumerate(lines):
        if ":" not in line or line[:1].isspace():
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if value in (">", ">-", "|", "|-"):
            folded = []
            for follow in lines[i + 1:]:
                if follow and not follow[0].isspace():
                    break
                folded.append(follow.strip())
            value = " ".join(part for part in folded if part)
        meta[key.strip()] = value.strip("'\"")
    return meta


def discover_agents(workspace):
    found = {}
    for scope, folder in (("user", Path.home() / ".claude" / "agents"), ("project", workspace / ".claude" / "agents")):
        if not folder.is_dir():
            continue
        for file in sorted(folder.glob("*.md")):
            meta = front_matter(file.read_text(encoding="utf-8", errors="replace"))
            key = meta.get("name") or file.stem
            found[key] = {"key": key, "file": str(file), "scope": scope,
                          "description": meta.get("description", ""), "model": meta.get("model")}
    return [agent for key, agent in sorted(found.items()) if key != "orchestrator"]


def claude_info():
    binary = shutil.which("claude")
    info = {"bin": binary, "version": None, "supportsBackground": False}
    if not binary:
        return info
    try:
        info["version"] = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        help_text = subprocess.run([binary, "--help"], capture_output=True, text=True, timeout=20).stdout
        agents = subprocess.run([binary, "agents", "--help"], capture_output=True, text=True, timeout=20).stdout
        info["supportsBackground"] = "--bg" in help_text and "--json" in agents
    except (subprocess.SubprocessError, OSError):
        pass
    return info


def detect_wsl():
    if IS_WINDOWS:
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def cmd_detect(args):
    workspace = Path(args.workspace or os.getcwd()).resolve()
    path = config_path(args)
    result = {
        "os": platform.system(),
        "wsl": detect_wsl(),
        "python": sys.executable,
        "claude": claude_info(),
        "terminals": [name for name in TERMINAL_ORDER if shutil.which(TERMINALS[name]["bin"])],
        "workspace": str(workspace),
        "agents": discover_agents(workspace),
        "defaultAgents": [p.stem for p in sorted(DEFAULT_AGENTS_DIR.glob("*.md"))],
        "skillDirs": [str(d) for d in (workspace / ".claude" / "skills", Path.home() / ".claude" / "skills") if d.is_dir()],
        "configPath": str(path),
        "existingConfig": json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None,
        "services": ["systemd", "none"] if (not IS_WINDOWS and shutil.which("systemctl")) else (["startup", "none"] if IS_WINDOWS else ["none"]),
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))


def role_title(key):
    if key in SPECIAL_TITLES:
        return SPECIAL_TITLES[key]
    return " ".join(SPECIAL_TITLES.get(part, part.capitalize()) for part in re.split(r"[-_]", key))


def pick_archetype(agent, taken):
    text = f"{agent['key']} {agent.get('description', '')}".lower()
    for archetype, pattern in ARCHETYPE_HINTS:
        if archetype not in taken and re.search(pattern, agent["key"].lower()):
            return archetype
    for archetype, pattern in ARCHETYPE_HINTS:
        if archetype not in taken and re.search(pattern, text):
            return archetype
    return next((a for a in ARCHETYPES if a not in taken), None)


def initials_of(label):
    words = [w for w in re.split(r"[\s·]+", label) if w]
    return "".join(w[0] for w in words[:2]).upper() or "??"


def build_roles(agents, selected, language, overrides):
    personas = PERSONAS.get(language, PERSONAS["en"])
    taken = set()
    roles = []
    by_key = {agent["key"]: agent for agent in agents}
    for key in selected:
        agent = by_key.get(key)
        if not agent:
            continue
        override = overrides.get(key, {})
        archetype = override.get("avatar") or pick_archetype(agent, taken)
        if archetype:
            taken.add(archetype)
        persona = personas.get(archetype) if archetype else None
        label = override.get("label") or (f"{persona} · {role_title(key)}" if persona else role_title(key))
        roles.append({"key": key, "label": label, "initials": override.get("initials") or initials_of(label),
                      "avatar": archetype, "agentFile": agent["file"]})
    return roles


def install_default_agents(workspace, names):
    target = workspace / ".claude" / "agents"
    target.mkdir(parents=True, exist_ok=True)
    report = {"installed": [], "skipped": []}
    for name in names:
        source = DEFAULT_AGENTS_DIR / f"{name}.md"
        destination = target / f"{name}.md"
        if not source.is_file():
            continue
        if destination.exists():
            report["skipped"].append(str(destination))
            continue
        shutil.copyfile(source, destination)
        report["installed"].append(str(destination))
    return report


def cmd_apply(args):
    answers = json.loads(Path(args.answers).read_text(encoding="utf-8"))
    workspace = Path(answers.get("workspace") or os.getcwd()).resolve()
    language = answers.get("language", "en")
    install_report = install_default_agents(workspace, answers.get("installAgents", []))
    agents = discover_agents(workspace)
    selected = answers.get("roles") or [a["key"] for a in agents]
    roles = build_roles(agents, selected, language, answers.get("roleOverrides", {}))
    terminal = answers.get("terminal")
    orchestrator = answers.get("orchestrator", {})
    persona = PERSONAS.get(language, PERSONAS["en"])["leader"]
    orchestrator_label = orchestrator.get("label") or f"{persona} · {ORCHESTRATOR_TITLE.get(language, 'Orchestrator')}"
    config = {
        "workspace": str(workspace),
        "officeDir": answers.get("officeDir", ".office"),
        "port": int(answers.get("port", 4777)),
        "language": language,
        "theme": answers.get("theme", "rpg"),
        "tokens": bool(answers.get("tokens", True)),
        "claudeBin": answers.get("claudeBin") or shutil.which("claude") or "claude",
        "terminal": TERMINALS[terminal]["command"] if terminal in TERMINALS else answers.get("terminalCommand", []),
        "maxParallelSessions": int(answers.get("maxParallelSessions", 3)),
        "agentDirs": [".claude/agents", "~/.claude/agents"],
        "skillDirs": answers.get("skillDirs") or [".claude/skills", "~/.claude/skills"],
        "orchestrator": {"skill": orchestrator.get("skill", "office-orchestrator"), "label": orchestrator_label,
                         "initials": initials_of(orchestrator_label), "avatar": "leader"},
        "roles": roles,
    }
    path = config_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copyfile(path, path.with_suffix(".json.bak"))
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    office_dir = Path(config["officeDir"])
    office_dir = office_dir if office_dir.is_absolute() else workspace / office_dir
    office_dir.mkdir(parents=True, exist_ok=True)
    service = answers.get("service", "none")
    service_report = install_service(path) if service in ("systemd", "startup") else None
    print(json.dumps({"config": str(path), "agents": install_report, "roles": roles,
                      "service": service_report, "url": f"http://127.0.0.1:{config['port']}"}, indent=2, ensure_ascii=False))


def server_url(config):
    return f"http://127.0.0.1:{config.get('port', 4777)}"


def is_up(config):
    try:
        with urllib.request.urlopen(server_url(config) + "/api/config", timeout=2) as res:
            return res.status == 200
    except OSError:
        return False


def server_command(path):
    python = sys.executable
    if IS_WINDOWS:
        pythonw = Path(python).with_name("pythonw.exe")
        python = str(pythonw) if pythonw.is_file() else python
    return [python, str(SERVER), "--config", str(path)]


def cmd_start(args):
    config = load_config(args)
    path = config_path(args)
    if is_up(config):
        print(f"Already running at {server_url(config)}")
        return
    if args.foreground:
        sys.exit(subprocess.call([sys.executable, str(SERVER), "--config", str(path)]))
    config_dir().mkdir(parents=True, exist_ok=True)
    log = log_path().open("a", encoding="utf-8")
    kwargs = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL, "cwd": str(PACKAGE_ROOT)}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(server_command(path), **kwargs)
    pid_path().write_text(str(process.pid), encoding="utf-8")
    for _ in range(20):
        if is_up(config):
            print(f"Agent Office running at {server_url(config)} (pid {process.pid})")
            return
        time.sleep(0.5)
    sys.exit(f"Server did not answer. See the log: {log_path()}")


def cmd_stop(args):
    if not pid_path().is_file():
        print("Not running (no pid file).")
        return
    pid = int(pid_path().read_text(encoding="utf-8").strip() or 0)
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            os.kill(pid, signal.SIGTERM)
        print(f"Stopped (pid {pid}).")
    except (OSError, ProcessLookupError):
        print("Process was not running.")
    pid_path().unlink(missing_ok=True)


def cmd_status(args):
    config = load_config(args)
    print(json.dumps({"running": is_up(config), "url": server_url(config), "config": str(config_path(args)),
                      "workspace": config.get("workspace"), "roles": [r["key"] for r in config.get("roles", [])]}, indent=2))


def cmd_open(args):
    config = load_config(args)
    if not is_up(config):
        cmd_start(args)
    webbrowser.open(server_url(config))


def systemd_unit(path):
    return f"""[Unit]
Description=Agent Office (Claude Code agent dashboard)

[Service]
ExecStart={sys.executable} {SERVER} --config {path}
Restart=on-failure
Environment=PATH={os.environ.get('PATH', '/usr/bin:/bin')}

[Install]
WantedBy=default.target
"""


def install_service(path):
    if IS_WINDOWS:
        startup = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        script = startup / "agent-office.cmd"
        python = server_command(path)[0]
        script.write_text(f'@echo off\r\nstart "" "{python}" "{SERVER}" --config "{path}"\r\n', encoding="utf-8")
        return {"type": "startup", "file": str(script), "note": "Starts at the next login. Run 'office start' to start now."}
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "agent-office.service"
    unit.write_text(systemd_unit(path), encoding="utf-8")
    steps = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", "agent-office.service"]]
    results = [subprocess.run(step, capture_output=True, text=True) for step in steps]
    return {"type": "systemd", "file": str(unit), "ok": all(r.returncode == 0 for r in results),
            "errors": [r.stderr.strip() for r in results if r.returncode != 0]}


def uninstall_service():
    if IS_WINDOWS:
        script = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "agent-office.cmd"
        script.unlink(missing_ok=True)
        return {"removed": str(script)}
    subprocess.run(["systemctl", "--user", "disable", "--now", "agent-office.service"], capture_output=True)
    unit = Path.home() / ".config" / "systemd" / "user" / "agent-office.service"
    unit.unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    return {"removed": str(unit)}


def cmd_service(args):
    if args.action == "install":
        print(json.dumps(install_service(config_path(args)), indent=2))
    else:
        print(json.dumps(uninstall_service(), indent=2))


def cmd_install_skills(args):
    target = Path.home() / ".claude" / "skills"
    target.mkdir(parents=True, exist_ok=True)
    copied = []
    for skill in sorted((PACKAGE_ROOT / "skills").iterdir()):
        if (skill / "SKILL.md").is_file():
            destination = target / skill.name
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(skill, destination)
            copied.append(str(destination))
    marker = config_dir() / "package-root"
    config_dir().mkdir(parents=True, exist_ok=True)
    marker.write_text(str(PACKAGE_ROOT), encoding="utf-8")
    print(json.dumps({"skills": copied, "packageRoot": str(PACKAGE_ROOT)}, indent=2))


def main():
    parser = argparse.ArgumentParser(prog="office", description="Agent Office: dashboard for Claude Code background agents")
    parser.add_argument("--config", help="config file (default: per-user config dir)")
    sub = parser.add_subparsers(dest="command", required=True)
    detect = sub.add_parser("detect", help="inspect this machine and workspace (JSON)")
    detect.add_argument("--workspace")
    apply = sub.add_parser("apply", help="write the config from a setup answers JSON")
    apply.add_argument("--answers", required=True)
    start = sub.add_parser("start", help="start the server in the background")
    start.add_argument("--foreground", action="store_true")
    sub.add_parser("stop", help="stop the server started by 'office start'")
    sub.add_parser("status", help="show whether the server is running")
    sub.add_parser("open", help="open the office in the browser (starts it if needed)")
    service = sub.add_parser("service", help="install or remove the login service")
    service.add_argument("action", choices=["install", "uninstall"])
    sub.add_parser("install-skills", help="copy the office skills to ~/.claude/skills (non-plugin install)")
    args = parser.parse_args()
    {"detect": cmd_detect, "apply": cmd_apply, "start": cmd_start, "stop": cmd_stop, "status": cmd_status,
     "open": cmd_open, "service": cmd_service, "install-skills": cmd_install_skills}[args.command](args)


if __name__ == "__main__":
    main()
