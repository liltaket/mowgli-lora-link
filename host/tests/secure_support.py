"""Shared helpers for OSCORE tests. Every key is generated per test."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

HAVE_AIOCOAP = importlib.util.find_spec("aiocoap") is not None
requires_aiocoap = unittest.skipUnless(
    HAVE_AIOCOAP, "OSCORE tests need the optional dependencies: pip install '.[secure]'"
)
requires_non_root = unittest.skipIf(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    "root ignores directory write permissions",
)


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class PairedContextDirs:
    """A freshly generated base/robot context pair in a private temp dir."""

    def __init__(self) -> None:
        from host.mowgli_lora.pair import generate_pair

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base_dir = self.root / "base"
        self.robot_dir = self.root / "robot"
        generate_pair(self.base_dir, self.robot_dir)

    def cleanup(self) -> None:
        for directory in (self.base_dir, self.robot_dir):
            if directory.is_dir():
                os.chmod(directory, 0o700)
        self._tmp.cleanup()


def simulate_crash(context):
    """Drop a context without aiocoap's clean shutdown, as a killed process."""
    inner, context._context = context._context, None
    lock, inner.lockfile = inner.lockfile, None
    lock.release()
