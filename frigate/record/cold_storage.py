"""Move older recordings to a second, usually larger and slower, disk or share."""

import datetime
import logging
import os
import shutil
import time
from multiprocessing.synchronize import Event as MpEvent
from pathlib import Path
from typing import Any

from frigate.config import CameraConfig, FrigateConfig
from frigate.const import RECORD_DIR
from frigate.models import Recordings
from frigate.util.cold_storage import (
    COLD_DIR_NAME,
    MARKER_NAME,
    cold_dir_of,
    is_cold,
    probe,
)
from frigate.util.media import remove_empty_directories

logger = logging.getLogger(__name__)

BATCH_SIZE = 1000
MAX_PASS_SECONDS = 30 * 60
MIN_FREE_BYTES = 2**30


def remove_empty_recording_directories(hot_root: Path, paths: set[Path]) -> None:
    """Remove empty directories without climbing out of the storage they are in."""
    hot_paths = {path for path in paths if cold_dir_of(f"{path}/") is None}
    remove_empty_directories(hot_root, hot_paths)

    for path in paths - hot_paths:
        cold_dir = cold_dir_of(f"{path}/")
        if cold_dir is None:
            continue

        try:
            remove_empty_directories(cold_dir, [path])
        except OSError as e:
            logger.debug("Failed to remove empty directory %s: %s", path, e)


class ColdStorageMover:
    """Move recordings that are older than the configured age."""

    def __init__(self, config: FrigateConfig, stop_event: MpEvent) -> None:
        self.config = config
        self.stop_event = stop_event

    def move_expired(self) -> None:
        """Run one pass over all cameras, resuming next pass if it takes too long."""
        deadline = time.monotonic() + MAX_PASS_SECONDS

        for camera in list(self.config.cameras.values()):
            if not camera.record.cold_storage.enabled:
                continue

            try:
                self._move_camera(camera, deadline)
            except OSError as e:
                logger.error("Failed to move %s to cold storage: %s", camera.name, e)

    def _move_camera(self, camera: CameraConfig, deadline: float) -> None:
        cold_dir = self._prepare(Path(camera.record.cold_storage.path))
        if cold_dir is None:
            return

        emptied: set[Path] = set()
        moved = 0

        try:
            for recording in self._expired_recordings(camera):
                if self.stop_event.is_set() or time.monotonic() > deadline:
                    break

                source = Path(recording.path)
                if self._move(recording.id, source, cold_dir):
                    moved += 1
                    emptied.add(source.parent)
        finally:
            remove_empty_recording_directories(Path(RECORD_DIR), emptied)
            if moved:
                logger.info(
                    "Moved %d recordings of %s to cold storage", moved, camera.name
                )

    def _expired_recordings(self, camera: CameraConfig) -> Any:
        """Yield recordings oldest first, without holding a query open meanwhile."""
        age = datetime.timedelta(days=camera.record.cold_storage.after_days)
        cutoff = (datetime.datetime.now() - age).timestamp()
        last_start = 0.0

        while True:
            batch = list(
                Recordings.select(Recordings.id, Recordings.path, Recordings.start_time)
                .where(
                    Recordings.camera == camera.name,
                    Recordings.start_time > last_start,
                    Recordings.end_time < cutoff,
                    ~is_cold(),
                )
                .order_by(Recordings.start_time)
                .limit(BATCH_SIZE)
                .namedtuples()
            )
            if not batch:
                return

            yield from batch
            last_start = batch[-1].start_time

    def _prepare(self, root: Path) -> Path | None:
        """Return the directory to move into, or None if the disk is not usable."""
        cold_dir = root / COLD_DIR_NAME
        marked = probe(cold_dir)

        if marked:
            return cold_dir

        if marked is None:
            logger.error("Cold storage at %s does not respond", root)
            return None

        if not root.is_dir():
            logger.error("Cold storage path %s does not exist, is it mounted?", root)
            return None

        holds_recordings = (
            Recordings.select()
            .where(Recordings.path.startswith(f"{cold_dir}/"))
            .exists()
        )
        if holds_recordings:
            logger.error(
                "Cold storage at %s should hold recordings but %s is missing, is it mounted?",
                root,
                cold_dir / MARKER_NAME,
            )
            return None

        cold_dir.mkdir(exist_ok=True)
        (cold_dir / MARKER_NAME).touch()
        return cold_dir

    def _move(self, id: str, source: Path, cold_dir: Path) -> bool:
        """Copy, repoint the database, then delete the original.

        The original is only deleted once the database points at a complete copy,
        so an interruption at any point leaves a playable recording. Emergency
        cleanup runs in another thread and may delete the original meanwhile, in
        which case the copy is dropped.
        """
        target = cold_dir / source.relative_to(RECORD_DIR)

        if not self._copy(source, target):
            return False

        repointed = (
            Recordings.update(path=str(target))
            .where(Recordings.id == id, Recordings.path == str(source))
            .execute()
        )
        if not repointed:
            target.unlink(missing_ok=True)
            return False

        try:
            source.unlink()
        except FileNotFoundError:
            target.unlink(missing_ok=True)
            return False

        return True

    def _copy(self, source: Path, target: Path) -> bool:
        """Copy a file, returning False if the original vanished or was emptied."""
        try:
            size = source.stat().st_size
        except FileNotFoundError:
            logger.debug("Skipping %s, the file is missing", source)
            return False

        target.parent.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(target.parent)
        # some network shares report a size of zero
        if usage.total and usage.free - size < MIN_FREE_BYTES:
            raise OSError("cold storage is full")

        partial = target.with_name(f"{target.name}.partial")
        try:
            shutil.copyfile(source, partial)
            # network shares may only report a failed write when it is flushed
            with open(partial, "rb+") as copy:
                os.fsync(copy.fileno())
            if partial.stat().st_size != size:
                return False
            partial.replace(target)
        except FileNotFoundError:
            return False
        finally:
            partial.unlink(missing_ok=True)

        return True
