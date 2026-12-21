"""Shut down sockets that outlive a deadline (slow or stalled peers)."""

from __future__ import annotations

import socket
import threading
import time


class DeadlineReaper:
    """One daemon thread that shuts down registered sockets past their deadline.

    ``shutdown`` makes a ``recv`` or ``send`` blocked on another thread return,
    so the thread that owns the socket finishes and closes it. A per-recv
    timeout cannot do this: a peer that sends one byte just before each
    timeout keeps the connection, and its thread, alive indefinitely.
    """

    def __init__(self, name: str, interval_s: float = 0.25) -> None:
        self._lock = threading.Lock()
        self._deadlines: dict[socket.socket, float] = {}
        self._stop = threading.Event()
        self._interval = interval_s
        self.expired = 0
        self._thread = threading.Thread(
            target=self._run, name=f"deadline-{name}", daemon=True
        )
        self._thread.start()

    def arm(self, sock: socket.socket, seconds: float) -> None:
        with self._lock:
            self._deadlines[sock] = time.monotonic() + seconds

    def disarm(self, sock: socket.socket) -> None:
        with self._lock:
            self._deadlines.pop(sock, None)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            now = time.monotonic()
            with self._lock:
                late = [sock for sock, end in self._deadlines.items() if now >= end]
                for sock in late:
                    del self._deadlines[sock]
            for sock in late:
                self.expired += 1
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:  # already closed by its owner
                    pass

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def close(self) -> None:
        self._stop.set()
