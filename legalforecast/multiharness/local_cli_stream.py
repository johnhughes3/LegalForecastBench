"""Mid-stream stdout/stderr drain for contained local CLI processes.

Capture is truncated while the child is still running so a runaway solver
cannot fill the historic 256 MiB disk cap. The receipt records truncation;
silent truncation is a defect.

A drain thread that misses its join may still be writing, so callers record
that miss through ``StreamDrain.mark_truncated()`` rather than assigning the
flag, and must not treat the rolling tail as a complete stream tail.

Whether a tail is complete is the drain's own answer, not the caller's:
``_drain_pipe`` signals it only after the read loop breaks on end of file, and
``StreamDrain.completed_tail()`` is the only way to read the tail. A thread
that died on a read error is neither alive nor complete, so liveness alone
cannot stand in for that signal (GitHub #771).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import IO

_TRUNCATION_MARKER = b"\n[truncated]\n"
_READ_CHUNK_BYTES = 65_536


@dataclass
class StreamDrain:
    """In-memory capture with a rolling tail, truncated at ``max_capture_bytes``."""

    max_capture_bytes: int
    tail_bytes: int
    captured: bytearray = field(default_factory=bytearray)
    tail: bytearray = field(default_factory=bytearray)
    truncated: bool = False
    completed: bool = False
    total: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def feed(self, chunk: bytes) -> None:
        """Accept one pipe chunk, keeping capture and tail bounded."""

        if not chunk:
            return
        with self._lock:
            self.total += len(chunk)
            self.tail.extend(chunk)
            overflow = len(self.tail) - self.tail_bytes
            if overflow > 0:
                del self.tail[:overflow]
            room = self.max_capture_bytes - len(self.captured)
            if room > 0:
                self.captured.extend(chunk[:room])
                if len(chunk) > room:
                    self.truncated = True
            else:
                self.truncated = True

    def mark_truncated(self) -> None:
        """Record truncation the drain thread cannot see, under the lock.

        A drain thread that missed its join may still be inside ``feed``, so
        the caller must not assign ``truncated`` directly.
        """

        with self._lock:
            self.truncated = True

    def mark_completed(self) -> None:
        """Record that this stream was read through to end of file.

        Only the drain thread may call this, and only once its read loop has
        seen end of file. Any other exit -- a read error, a cancelled thread --
        must leave the stream incomplete.
        """

        with self._lock:
            self.completed = True

    def finish(self) -> tuple[bytes, bool]:
        """Return bounded capture bytes and whether truncation occurred."""

        with self._lock:
            raw = bytes(self.captured)
            truncated = self.truncated or self.total > self.max_capture_bytes
            if truncated:
                marker = _TRUNCATION_MARKER[: self.max_capture_bytes]
                raw = raw[: max(0, self.max_capture_bytes - len(marker))] + marker
                raw = raw[: self.max_capture_bytes]
            return raw, truncated

    def completed_tail(self) -> bytes | None:
        """Return the rolling tail, or ``None`` when it is not the stream tail.

        The tail is only the true end of the stream once the drain thread has
        read to end of file, so callers parsing a trailing envelope out of it
        get nothing until then. Reading the flag and the bytes under one lock
        keeps a caller from acting on a tail that grew after the check.
        """

        with self._lock:
            return bytes(self.tail) if self.completed else None


def start_pipe_drain(pipe: IO[bytes], drain: StreamDrain) -> threading.Thread:
    """Read ``pipe`` on a daemon thread until EOF."""

    thread = threading.Thread(
        target=_drain_pipe,
        args=(pipe, drain),
        daemon=True,
        name="local-cli-stream-drain",
    )
    thread.start()
    return thread


def join_pipe_drains(
    threads: Sequence[threading.Thread],
    *,
    timeout_seconds: float,
) -> bool:
    """Wait for drain threads after the child has exited or been killed.

    Return True only if every thread finished. A timed-out join means unread
    pipe bytes may remain, so the caller must record truncation rather than
    treat a short capture as complete.

    This is an aggregate liveness answer, not a per-stream completeness one:
    ask ``StreamDrain.completed_tail()`` before trusting a stream's tail.
    """

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    finished = True
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if thread.is_alive():
                finished = False
            continue
        thread.join(timeout=remaining)
        if thread.is_alive():
            finished = False
    return finished


def _drain_pipe(pipe: IO[bytes], drain: StreamDrain) -> None:
    try:
        while True:
            chunk = pipe.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            drain.feed(chunk)
        # Reached only by the end-of-file break, never by the exception path:
        # a read that raised leaves bytes unread, and the thread it kills is
        # indistinguishable from a clean one by liveness alone (GitHub #771).
        drain.mark_completed()
    except (OSError, ValueError):
        # A failed or closed pipe can leave a short capture even if the thread
        # joins on time and its last bytes form a valid JSON record.
        drain.mark_truncated()
        raise
    finally:
        pipe.close()
