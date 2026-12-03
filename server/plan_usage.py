import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"
POLL_SECONDS = 120
RETRY_SECONDS = 300
WINDOWS = ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")

_lock = threading.Lock()
_snapshot = {"windows": [], "fetchedAt": None, "error": None}


def snapshot():
    with _lock:
        return dict(_snapshot)


def _access_token():
    try:
        raw = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "credentials"
    oauth = raw.get("claudeAiOauth") or {}
    token = oauth.get("accessToken")
    if not token:
        return None, "credentials"
    expires_at = oauth.get("expiresAt")
    if isinstance(expires_at, (int, float)) and expires_at / 1000 < time.time():
        return None, "expired"
    return token, None


def _parse(payload):
    windows = []
    for key in WINDOWS:
        window = payload.get(key)
        if not isinstance(window, dict) or not isinstance(window.get("utilization"), (int, float)):
            continue
        windows.append({"key": key, "percent": float(window["utilization"]), "resetsAt": window.get("resets_at")})
    return windows


def _fetch():
    token, error = _access_token()
    if error:
        return None, error
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "agent-office",
    })
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return None, "expired" if err.code == 401 else f"http {err.code}"
    except (urllib.error.URLError, OSError, ValueError):
        return None, "network"
    if not isinstance(payload, dict):
        return None, "format"
    windows = _parse(payload)
    return (windows, None) if windows else (None, "format")


def _poll():
    while True:
        windows, error = _fetch()
        with _lock:
            if windows is not None:
                _snapshot.update(windows=windows, fetchedAt=time.time() * 1000, error=None)
            else:
                _snapshot["error"] = error
        time.sleep(POLL_SECONDS if error is None else RETRY_SECONDS)


def start():
    threading.Thread(target=_poll, daemon=True).start()
