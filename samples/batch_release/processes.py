"""Process and fork helpers for the inbound batch-lock sample.

The acceptance scenarios deliberately fork real child processes (the release
tool forks a read-only checker; cooperating publishers and lock holders live in
separate processes).  Every child reports through a pipe and exits with
``os._exit`` so it never resumes the parent's pytest/runtime teardown.
"""

from __future__ import annotations

import json
import os
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from filelock import FileLock, Timeout

ChildFn = Callable[[], Any]


def _read_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def fork_json(child: ChildFn) -> tuple[int, dict[str, Any]]:
    """Fork and run *child* in the child process; return ``(wait_status, payload)``.

    The child's return value must be JSON-serializable.  Exceptions are captured
    as ``{"ok": False, ...}`` instead of killing the parent.
    """
    read_fd, write_fd = os.pipe()
    child_pid = os.fork()
    if child_pid == 0:  # pragma: no cover - exercised by the sample acceptance
        os.close(read_fd)
        try:
            result = child()
            payload: dict[str, Any] = {"ok": True, "result": result}
        except BaseException as error:  # noqa: BLE001 - report any child failure
            payload = {
                "ok": False,
                "error": f"{type(error).__name__}: {error}",
                "traceback": traceback.format_exc(),
            }
        try:
            os.write(write_fd, json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
        finally:
            os.close(write_fd)
        os._exit(0 if payload.get("ok") else 71)

    os.close(write_fd)
    raw = _read_fd(read_fd)
    os.close(read_fd)
    _, wait_status = os.waitpid(child_pid, 0)
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {"ok": False, "error": "child produced no output"}
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {"ok": False, "error": f"child output was not JSON: {raw[:500]!r}"}
    payload["_wait_status"] = wait_status
    return wait_status, payload


def probe_lock(path: str | os.PathLike[str], timeout: float = 0.25) -> dict[str, Any]:
    """Attempt one bounded acquire in the current process and report the outcome."""
    lock = FileLock(os.fspath(path), timeout=timeout, poll_interval=0.02)
    try:
        lock.acquire()
    except Timeout:
        return {"held": True, "pid": os.getpid()}
    lock.release()
    return {"held": False, "pid": os.getpid()}


def probe_lock_held(path: str | os.PathLike[str], timeout: float = 0.25) -> bool:
    """Authoritative cross-process check: fork a fresh probe against *path*."""
    _, payload = fork_json(lambda: probe_lock(path, timeout))
    result = payload.get("result") or {}
    return bool(result.get("held"))


@dataclass
class LockHolder:
    """A forked process that holds an ordinary ``FileLock`` until released."""

    pid: int
    ready: dict[str, Any]
    _cmd_write: int
    _done_read: int
    _ready_read: int

    def release(self, *, timeout: float = 5.0) -> dict[str, Any]:
        try:
            os.write(self._cmd_write, b"release\n")
        except OSError:
            pass
        raw = _read_fd(self._done_read)
        try:
            done = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            done = {"raw": raw.decode("utf-8", "replace")}
        _, status = os.waitpid(self.pid, 0)
        for fd in (self._cmd_write, self._done_read, self._ready_read):
            with _suppress_oserror():
                os.close(fd)
        done["_wait_status"] = status
        return done


class _suppress_oserror:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return issubclass(exc_type or OSError, OSError)


def start_lock_holder(
    path: str | os.PathLike[str],
    *,
    label: str = "holder",
    modify_marker: str | os.PathLike[str] | None = None,
    modify_text: str = "held-and-modified",
    acquire_timeout: float = 5.0,
    auto_release_seconds: float | None = None,
) -> LockHolder:
    """Fork a child that acquires *path*, optionally writes a modification marker,
    and keeps the lock until :meth:`LockHolder.release` or *auto_release_seconds*."""
    path_text = os.fspath(path)
    marker_text = None if modify_marker is None else os.fspath(modify_marker)

    ready_read, ready_write = os.pipe()
    cmd_read, cmd_write = os.pipe()
    done_read, done_write = os.pipe()
    child_pid = os.fork()
    if child_pid == 0:  # pragma: no cover - exercised by the sample acceptance
        os.close(ready_read)
        os.close(cmd_write)
        os.close(done_read)
        try:
            lock = FileLock(path_text, timeout=acquire_timeout, poll_interval=0.02)
            lock.acquire()
            marker = None
            if marker_text is not None:
                marker_path = Path(marker_text)
                marker_path.parent.mkdir(parents=True, exist_ok=True)
                marker_path.write_text(f"{modify_text}\npid={os.getpid()}\nlabel={label}\n", encoding="utf-8")
                marker = marker_text
            os.write(
                ready_write,
                json.dumps({"ready": True, "pid": os.getpid(), "label": label, "marker": marker}).encode("utf-8"),
            )
            if auto_release_seconds is not None:
                time.sleep(auto_release_seconds)
                lock.release()
                os.write(
                    done_write,
                    json.dumps({"released": True, "pid": os.getpid(), "label": label, "auto": True}).encode("utf-8"),
                )
            else:
                while True:
                    command = os.read(cmd_read, 16)
                    if not command or b"release" in command:
                        break
                lock.release()
                os.write(
                    done_write,
                    json.dumps({"released": True, "pid": os.getpid(), "label": label}).encode("utf-8"),
                )
        except BaseException as error:  # noqa: BLE001
            error_payload = json.dumps(
                {"error": f"{type(error).__name__}: {error}", "traceback": traceback.format_exc()}
            ).encode("utf-8")
            for error_fd in (done_write, ready_write):
                with _suppress_oserror():
                    os.write(error_fd, error_payload)
        finally:
            for fd in (ready_write, cmd_read, done_write):
                with _suppress_oserror():
                    os.close(fd)
        os._exit(0)

    os.close(ready_write)
    os.close(cmd_read)
    os.close(done_write)
    ready_raw = os.read(ready_read, 65536)
    try:
        ready = json.loads(ready_raw.decode("utf-8")) if ready_raw else {"ready": False}
    except json.JSONDecodeError:
        ready = {"ready": False, "raw": ready_raw.decode("utf-8", "replace")}
    return LockHolder(
        pid=child_pid,
        ready=ready,
        _cmd_write=cmd_write,
        _done_read=done_read,
        _ready_read=ready_read,
    )
