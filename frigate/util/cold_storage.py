"""Recognize and safely access recordings kept in cold storage."""

import logging
import os
import threading
from pathlib import Path

from peewee import Expression

from frigate.models import Recordings

logger = logging.getLogger(__name__)

# Every cold recording lives below a directory with this name, which is how it is
# recognized. Relying on the configured path instead would turn cold recordings
# back into hot ones as soon as the option is changed or removed.
COLD_DIR_NAME = "cold_recordings"
# Proves the disk is mounted: an unmounted disk leaves an empty directory behind
MARKER_NAME = ".frigate_cold_storage"
PROBE_TIMEOUT_SECONDS = 15

_pending_probes: dict[Path, threading.Thread] = {}


def is_cold() -> Expression:
    """Return the query condition matching recordings in cold storage."""
    return Recordings.path.contains(f"/{COLD_DIR_NAME}/")


def cold_dir_of(path: str) -> Path | None:
    """Return the cold storage directory holding a path, or None if it is not cold."""
    root, separator, _ = path.partition(f"/{COLD_DIR_NAME}/")
    return Path(root, COLD_DIR_NAME) if separator else None


def _marker_exists(cold_dir: Path) -> bool:
    return (cold_dir / MARKER_NAME).exists()


def probe(cold_dir: Path) -> bool | None:
    """Return whether the marker is present, or None if the disk does not respond.

    File access on an unreachable network share can block for as long as the
    server is away, so it happens in a thread that can be left behind.
    """
    pending = _pending_probes.get(cold_dir)
    if pending and pending.is_alive():
        return None

    result: list[bool] = []

    def check() -> None:
        try:
            result.append(_marker_exists(cold_dir))
        except OSError as e:
            logger.debug("Checking cold storage at %s failed: %s", cold_dir, e)

    thread = threading.Thread(target=check, name="cold_storage_probe", daemon=True)
    _pending_probes[cold_dir] = thread
    thread.start()
    thread.join(PROBE_TIMEOUT_SECONDS)
    return result[0] if result else None


class RecordingFiles:
    """Delete and look up recording files, tolerating cold storage being away.

    Whether a cold disk is online is only checked once, so create an instance per
    cleanup pass.
    """

    def __init__(self) -> None:
        self._offline: dict[Path, bool] = {}

    def delete(self, path: Path) -> bool:
        """Delete a file, returning False if its database entry must be kept."""
        cold_dir = cold_dir_of(str(path))

        if cold_dir is None:
            path.unlink(missing_ok=True)
            return True

        if self._is_offline(cold_dir):
            return False

        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Failed to delete %s, will try again: %s", path, e)
            return False

        return True

    def is_missing(self, path: str) -> bool:
        """Return whether a file is known to be gone rather than unreachable."""
        cold_dir = cold_dir_of(path)

        if cold_dir is None:
            return not os.path.exists(path)

        if self._is_offline(cold_dir):
            return False

        try:
            os.stat(path)
        except FileNotFoundError:
            return True
        except OSError as e:
            logger.warning("Failed to check %s: %s", path, e)

        return False

    def _is_offline(self, cold_dir: Path) -> bool:
        if cold_dir not in self._offline:
            self._offline[cold_dir] = not probe(cold_dir)
            if self._offline[cold_dir]:
                logger.warning(
                    "Cold storage at %s is offline, keeping its recordings", cold_dir
                )

        return self._offline[cold_dir]
