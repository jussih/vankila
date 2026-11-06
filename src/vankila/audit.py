"""An append-only record of security events, kept on the host for forensics after a session.

One JSON object per line, in `$XDG_STATE_HOME/vankila/audit/<machine>.jsonl`. That is
outside every mount (`check_mountable` refuses the state directory), so the guest can't
edit or delete what has been written. It can only add to it, through the events it causes,
such as blocked connections; their fields are guest-controlled and stored as JSON strings,
whose escaping keeps control characters out of a terminal that later prints the file.

Logging never stops a session: a write that fails warns once and carries on.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import Project, state_home
from .ui import warn

MAX_LOG_BYTES = 16 * 1024 * 1024
LOGS_KEPT = 5           # the live log plus rotated ones, so a guest flooding it loses only the oldest

# Ties every line one `vk` process writes together, across concurrent sessions.
SESSION_ID = secrets.token_hex(6)

_warned = False


def audit_dir() -> Path:
    # Not under projects/<machine>/, so `vk rm --state` doesn't take the evidence with it.
    return state_home() / "audit"


def log_path(project: Project) -> Path:
    return audit_dir() / f"{project.machine}.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _entry(project: Project, event: str, fields: dict) -> dict:
    return {
        "ts": _now(),
        "event": event,
        "session": SESSION_ID,
        "pid": os.getpid(),
        "machine": project.machine,
        "root": str(project.root),
        **fields,
    }


@contextmanager
def _locked(project: Project) -> Iterator[int]:
    """The log open for appending, with concurrent `vk` processes kept out."""
    directory = audit_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(directory / f"{project.machine}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _rotate(log_path(project))
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(log_path(project), flags, 0o600)
        try:
            yield fd
        finally:
            os.close(fd)


def _rotate(path: Path) -> None:
    try:
        if path.stat().st_size < MAX_LOG_BYTES:
            return
    except FileNotFoundError:
        return
    for index in range(LOGS_KEPT - 1, 0, -1):
        older = path.with_name(f"{path.name}.{index}")
        if index == LOGS_KEPT - 1:
            older.unlink(missing_ok=True)
        newer = path if index == 1 else path.with_name(f"{path.name}.{index - 1}")
        if newer.exists():
            newer.rename(older)


def _write(fd: int, entries: list[dict]) -> None:
    # ensure_ascii escapes every control and non-ASCII character in guest-supplied text.
    data = "".join(json.dumps(entry, default=str) + "\n" for entry in entries).encode()
    while data:
        data = data[os.write(fd, data):]


def _failed(err: Exception) -> None:
    global _warned
    if not _warned:
        _warned = True
        warn(f"Could not write the audit log: {err}")


def record(project: Project, event: str, **fields) -> None:
    """Append one event. Never pass secret values: names, hosts and sources only."""
    try:
        with _locked(project) as fd:
            _write(fd, [_entry(project, event, fields)])
    except (OSError, TypeError, ValueError) as err:
        _failed(err)


def _seen_path(project: Project) -> Path:
    return audit_dir() / f"{project.machine}.seen.json"


def _digest(event: dict) -> str:
    return hashlib.sha256(json.dumps(event, sort_keys=True, default=str).encode()).hexdigest()[:24]


def log_denials(project: Project, events: list[dict]) -> int:
    """Log the blocked connections not logged before. smolvm reports all it still holds each time."""
    if not events:
        # A stopped VM or a failed call says nothing about what smolvm dropped.
        return 0
    try:
        with _locked(project) as fd:
            try:
                seen = json.loads(_seen_path(project).read_text())
                seen = [item for item in seen if isinstance(item, str)] if isinstance(seen, list) else []
            except (OSError, ValueError):
                seen = []
            known = set(seen)
            current: dict[str, None] = {}
            fresh = []
            for event in events:
                if not isinstance(event, dict):
                    continue
                digest = _digest(event)
                if digest not in known and digest not in current:
                    fresh.append(_entry(project, "egress.denied", {"denial": event}))
                current[digest] = None
            if fresh:
                _write(fd, fresh)
            # Only what smolvm still holds: an event it dropped can't come back, so its
            # digest isn't needed. That bounds this by smolvm's own buffer, with no cap
            # that could forget an event smolvm still reports and log it again.
            # A response with nothing usable keeps the old list, as an empty one does.
            if current and list(current) != seen:
                tmp = _seen_path(project).with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(list(current)))
                os.replace(tmp, _seen_path(project))
            return len(fresh)
    except (OSError, TypeError, ValueError) as err:
        _failed(err)
        return 0


def collect_denials(smol, project: Project) -> list[dict]:
    """Fetch smolvm's blocked connections and log the new ones. Call before a VM stops or goes away."""
    try:
        events = smol.denials(project.machine)
    except (OSError, ValueError) as err:
        record(project, "audit.denials_unavailable", error=str(err))
        return []
    log_denials(project, events)
    return events


def read_entries(project: Project) -> list[dict]:
    """Every entry still on disk, oldest first, rotated logs included."""
    path = log_path(project)
    files = [path.with_name(f"{path.name}.{index}") for index in range(LOGS_KEPT - 1, 0, -1)] + [path]
    entries = []
    for file in files:
        try:
            lines = file.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def text_digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()
