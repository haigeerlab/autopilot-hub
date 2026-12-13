"""Zero-privacy local execution metrics ledger (`core/metrics.py`).

Stdlib only; Python 3.9+ compatible.
Appends a minimal 5-field JSON line to `<AUTOPILOT_STATE_DIR>/metrics.jsonl`
(default `~/.autopilot/metrics.jsonl`) ONLY for non-readonly mutating commands.
Uses directory fd + `O_NOFOLLOW` + trailing newline + schema checks so symlink,
hardlink, FIFO, 0-byte, and foreign schema files are rejected atomically.
"""
from __future__ import annotations

import datetime
import json
import os
import stat
from pathlib import Path

METRICS_SCHEMA = "autopilot.metrics/v1"
METRICS_KEYS = frozenset({"schema", "ts", "cmd", "exitCode", "durationMs"})


def resolve_state_dir(state_dir: str | Path | None = None) -> Path:
    """Resolve metrics state directory honoring `AUTOPILOT_STATE_DIR`."""
    if state_dir is not None:
        return Path(state_dir).expanduser()
    env_dir = os.environ.get("AUTOPILOT_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".autopilot"


def _open_safe_dir_fd(sdir: Path, o_directory: int, o_nofollow: int) -> int | None:
    try:
        dir_fd = os.open(sdir, os.O_RDONLY | o_directory | o_nofollow)
        if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
            os.close(dir_fd)
            return None
        return dir_fd
    except FileNotFoundError:
        sdir.mkdir(parents=True, mode=0o700, exist_ok=True)
        dir_fd = os.open(sdir, os.O_RDONLY | o_directory | o_nofollow)
        if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
            os.close(dir_fd)
            return None
        os.fchmod(dir_fd, 0o700)
        return dir_fd


def _valid_existing_metrics_fd(fd: int) -> bool:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        return False
    if st.st_nlink != 1:
        return False
    if st.st_size <= 0:
        return False
    if os.pread(fd, 1, st.st_size - 1) != b"\n":
        return False
    head = os.pread(fd, 512, 0)
    if b"\n" not in head:
        return False
    first_line = head.split(b"\n", 1)[0]
    try:
        obj = json.loads(first_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(obj, dict):
        return False
    if set(obj.keys()) != METRICS_KEYS:
        return False
    return obj.get("schema") == METRICS_SCHEMA


def record_metric(
    cmd: str,
    exit_code: int,
    duration_ms: int,
    *,
    state_dir: str | Path | None = None,
) -> bool:
    """Atomically append one 5-field metric line; return True on write, False on skip/failure."""
    o_nofollow = getattr(os, "O_NOFOLLOW", None)
    o_nonblock = getattr(os, "O_NONBLOCK", None)
    o_directory = getattr(os, "O_DIRECTORY", None)
    if o_nofollow is None or o_nonblock is None or o_directory is None:
        return False

    try:
        sdir = resolve_state_dir(state_dir)
        dir_fd = _open_safe_dir_fd(sdir, o_directory, o_nofollow)
        if dir_fd is None:
            return False

        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = json.dumps(
            {
                "schema": METRICS_SCHEMA,
                "ts": ts,
                "cmd": str(cmd),
                "exitCode": int(exit_code),
                "durationMs": max(0, int(duration_ms)),
            },
            ensure_ascii=True,
            separators=(",", ":"),
        ) + "\n"
        payload = line.encode("utf-8")

        try:
            try:
                fd = os.open(
                    "metrics.jsonl",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nonblock | o_nofollow,
                    0o600,
                    dir_fd=dir_fd,
                )
                try:
                    return os.write(fd, payload) == len(payload)
                finally:
                    os.close(fd)
            except FileExistsError:
                fd = os.open(
                    "metrics.jsonl",
                    os.O_RDWR | os.O_APPEND | o_nonblock | o_nofollow,
                    dir_fd=dir_fd,
                )
                try:
                    if not _valid_existing_metrics_fd(fd):
                        return False
                    return os.write(fd, payload) == len(payload)
                finally:
                    os.close(fd)
        finally:
            os.close(dir_fd)
    except Exception:
        return False
