"""Tests for moving recordings to cold storage."""

import datetime
import logging
import os
import shutil
import tempfile
import threading
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import MagicMock, patch

from peewee_migrate import Router
from playhouse.sqlite_ext import SqliteExtDatabase
from playhouse.sqliteq import SqliteQueueDatabase
from pydantic import ValidationError

from frigate.config import FrigateConfig
from frigate.models import (
    Event,
    Previews,
    Recordings,
    RecordingsToDelete,
    ReviewSegment,
    UserReviewStatus,
)
from frigate.record import cold_storage
from frigate.record.cleanup import RecordingCleanup
from frigate.record.cold_storage import ColdStorageMover
from frigate.storage import StorageMaintainer
from frigate.test.const import TEST_DB, TEST_DB_CLEANUPS
from frigate.util import cold_storage as cold_storage_util
from frigate.util.media import sync_recordings

DAY = 24 * 60 * 60
CONTENT = b"segment"
DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


class ColdStorageTestCase(unittest.TestCase):
    def setUp(self):
        migrate_db = SqliteExtDatabase(TEST_DB)
        del logging.getLogger("peewee_migrate").handlers[:]
        Router(migrate_db).run()
        migrate_db.close()
        self.db = SqliteQueueDatabase(TEST_DB)
        self.db.bind(
            [
                Event,
                Previews,
                Recordings,
                RecordingsToDelete,
                ReviewSegment,
                UserReviewStatus,
            ]
        )

        self.root = tempfile.mkdtemp()
        self.hot = os.path.join(self.root, "recordings")
        self.cold = os.path.join(self.root, "cold")
        os.mkdir(self.hot)
        os.mkdir(self.cold)
        self.now = datetime.datetime.now().timestamp()

        for module in (
            "frigate.record.cleanup",
            "frigate.record.cold_storage",
            "frigate.storage",
            "frigate.util.media",
        ):
            patcher = patch(f"{module}.RECORD_DIR", self.hot)
            patcher.start()
            self.addCleanup(patcher.stop)

        reserve = patch.object(cold_storage, "MIN_FREE_BYTES", 0)
        reserve.start()
        self.addCleanup(reserve.stop)

    def tearDown(self):
        self.db.stop()
        self.db.close()
        shutil.rmtree(self.root)
        for file in TEST_DB_CLEANUPS:
            Path(file).unlink(missing_ok=True)

    def config(self, camera_record: dict | None = None, **cold) -> FrigateConfig:
        return FrigateConfig(
            mqtt={"host": "mqtt"},
            record={
                "enabled": True,
                "continuous": {"days": 365},
                "cold_storage": {
                    "enabled": True,
                    "path": self.cold,
                    "after_days": 7,
                    **cold,
                },
            },
            cameras={
                "front_door": {
                    "ffmpeg": {
                        "inputs": [
                            {"path": "rtsp://10.0.0.1:554/video", "roles": ["detect"]}
                        ]
                    },
                    "detect": {"height": 1080, "width": 1920, "fps": 5},
                    "record": camera_record or {},
                }
            },
        )

    def mover(self, config: FrigateConfig | None = None) -> ColdStorageMover:
        stop_event = MagicMock()
        stop_event.is_set.return_value = False
        return ColdStorageMover(config or self.config(), stop_event)

    def add_recording(self, id: str, age_days: float, size: float = 8) -> Path:
        path = Path(self.hot, "2026-01-01", "05", "front_door", f"{id}.mp4")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(CONTENT)
        start = self.now - age_days * DAY
        Recordings.insert(
            id=id,
            camera="front_door",
            path=str(path),
            start_time=start,
            end_time=start + 10,
            duration=10,
            motion=0,
            objects=0,
            dBFS=0,
            segment_size=size,
        ).execute()
        return path

    def stored_path(self, id: str) -> Path:
        return Path(Recordings.get(Recordings.id == id).path)

    def add_cold_recording(self, id: str, age_days: float) -> Path:
        self.add_recording(id, age_days)
        self.mover().move_expired()
        path = self.stored_path(id)
        assert path.is_relative_to(self.cold)
        return path

    def unmount_cold(self) -> None:
        """An unmounted disk leaves an empty mount point behind."""
        shutil.move(self.cold, f"{self.cold}-unmounted")
        os.mkdir(self.cold)

    def remount_cold(self) -> None:
        os.rmdir(self.cold)
        shutil.move(f"{self.cold}-unmounted", self.cold)


class TestColdStorageConfig(ColdStorageTestCase):
    def test_disabled_by_default(self):
        config = FrigateConfig(mqtt={"host": "mqtt"}, cameras={})
        self.assertFalse(config.record.cold_storage.enabled)

    def test_camera_overrides_global(self):
        config = self.config(camera_record={"cold_storage": {"after_days": 30}})
        camera = config.cameras["front_door"].record.cold_storage
        self.assertEqual(camera.after_days, 30)
        self.assertEqual(camera.path, self.cold)

    def test_rejects_relative_path(self):
        with self.assertRaises(ValidationError):
            self.config(path="cold")

    def test_rejects_path_inside_recordings(self):
        with self.assertRaises(ValidationError):
            self.config(path="/media/frigate/recordings/cold")


class TestColdStorageMover(ColdStorageTestCase):
    def test_moves_old_recording(self):
        hot_path = self.add_recording("old", age_days=8)

        self.mover().move_expired()

        cold_path = self.stored_path("old")
        self.assertTrue(cold_path.is_relative_to(self.cold))
        self.assertEqual(
            cold_path.parts[-4:], ("2026-01-01", "05", "front_door", "old.mp4")
        )
        self.assertEqual(cold_path.read_bytes(), CONTENT)
        self.assertFalse(hot_path.exists())

    def test_leaves_recent_recording(self):
        hot_path = self.add_recording("recent", age_days=6)

        self.mover().move_expired()

        self.assertEqual(self.stored_path("recent"), hot_path)
        self.assertTrue(hot_path.exists())

    def test_does_nothing_when_disabled(self):
        hot_path = self.add_recording("old", age_days=8)

        self.mover(self.config(enabled=False)).move_expired()

        self.assertEqual(self.stored_path("old"), hot_path)
        self.assertEqual(os.listdir(self.cold), [])

    def test_second_pass_leaves_cold_recordings_in_place(self):
        cold_path = self.add_cold_recording("old", age_days=8)

        self.mover().move_expired()

        self.assertEqual(self.stored_path("old"), cold_path)
        self.assertEqual(cold_path.read_bytes(), CONTENT)

    def test_moves_everything_across_batches(self):
        for idx in range(5):
            self.add_recording(f"old{idx}", age_days=20 - idx)

        with patch.object(cold_storage, "BATCH_SIZE", 2):
            self.mover().move_expired()

        for idx in range(5):
            self.assertTrue(self.stored_path(f"old{idx}").is_relative_to(self.cold))

    def test_missing_file_does_not_block_the_rest(self):
        self.add_recording("missing", age_days=9).unlink()
        self.add_recording("old", age_days=8)

        self.mover().move_expired()

        self.assertTrue(self.stored_path("missing").is_relative_to(self.hot))
        self.assertTrue(self.stored_path("old").is_relative_to(self.cold))

    def test_refuses_path_that_does_not_exist(self):
        os.rmdir(self.cold)
        hot_path = self.add_recording("old", age_days=8)

        with self.assertLogs("frigate.record.cold_storage", "ERROR"):
            self.mover().move_expired()

        self.assertTrue(hot_path.exists())
        self.assertFalse(os.path.exists(self.cold))

    def test_refuses_empty_mount_point_when_cold_recordings_exist(self):
        self.add_cold_recording("old", age_days=9)
        self.unmount_cold()
        hot_path = self.add_recording("newer", age_days=8)

        with self.assertLogs("frigate.record.cold_storage", "ERROR"):
            self.mover().move_expired()

        self.assertTrue(hot_path.exists())
        self.assertEqual(os.listdir(self.cold), [])

    def test_stops_when_cold_storage_is_full(self):
        hot_path = self.add_recording("old", age_days=8)

        with (
            patch.object(
                cold_storage.shutil, "disk_usage", return_value=DiskUsage(10, 10, 0)
            ),
            self.assertLogs("frigate.record.cold_storage", "WARNING"),
        ):
            self.mover().move_expired()

        self.assertEqual(self.stored_path("old"), hot_path)
        self.assertTrue(hot_path.exists())

    def test_keeps_original_when_copy_fails(self):
        hot_path = self.add_recording("old", age_days=8)

        with (
            patch.object(
                cold_storage.shutil, "copyfile", side_effect=OSError("disk error")
            ),
            self.assertLogs("frigate.record.cold_storage", "ERROR"),
        ):
            self.mover().move_expired()

        self.assertEqual(self.stored_path("old"), hot_path)
        self.assertEqual(hot_path.read_bytes(), CONTENT)

    def test_discards_copy_of_segment_emptied_while_copying(self):
        """Emergency cleanup empties a file before it unlinks it."""
        hot_path = self.add_recording("old", age_days=8)
        copyfile = shutil.copyfile

        def copy_after_truncate(src, dst):
            Path(src).write_bytes(b"")
            return copyfile(src, dst)

        with patch.object(
            cold_storage.shutil, "copyfile", side_effect=copy_after_truncate
        ):
            self.mover().move_expired()

        self.assertEqual(self.stored_path("old"), hot_path)
        self.assertEqual(list(Path(self.cold).rglob("*.mp4*")), [])

    def test_discards_copy_of_segment_deleted_while_copying(self):
        self.add_recording("old", age_days=8)
        copyfile = shutil.copyfile

        def copy_then_delete(src, dst):
            copyfile(src, dst)
            Path(src).unlink()
            Recordings.delete().where(Recordings.id == "old").execute()

        with patch.object(
            cold_storage.shutil, "copyfile", side_effect=copy_then_delete
        ):
            self.mover().move_expired()

        self.assertEqual(Recordings.select().count(), 0)
        self.assertEqual(list(Path(self.cold).rglob("*.mp4*")), [])

    def test_keeps_original_when_share_rejects_the_flushed_copy(self):
        """Network shares can report a failed write only once it is flushed."""
        hot_path = self.add_recording("old", age_days=8)

        with (
            patch.object(cold_storage.os, "fsync", side_effect=OSError("quota")),
            self.assertLogs("frigate.record.cold_storage", "ERROR"),
        ):
            self.mover().move_expired()

        self.assertEqual(self.stored_path("old"), hot_path)
        self.assertEqual(hot_path.read_bytes(), CONTENT)
        self.assertEqual(list(Path(self.cold).rglob("*.mp4*")), [])

    def test_moves_to_share_that_does_not_report_its_size(self):
        self.add_recording("old", age_days=8)

        with patch.object(
            cold_storage.shutil, "disk_usage", return_value=DiskUsage(0, 0, 0)
        ):
            self.mover().move_expired()

        self.assertTrue(self.stored_path("old").is_relative_to(self.cold))

    def test_skips_share_that_does_not_respond(self):
        hot_path = self.add_recording("old", age_days=8)
        server_back = threading.Event()
        self.addCleanup(server_back.set)

        with (
            patch.object(cold_storage_util, "PROBE_TIMEOUT_SECONDS", 0.05),
            patch.object(
                cold_storage_util,
                "_marker_exists",
                side_effect=lambda _: server_back.wait(),
            ),
            self.assertLogs("frigate.record.cold_storage", "ERROR"),
        ):
            self.mover().move_expired()

        self.assertEqual(self.stored_path("old"), hot_path)
        self.assertTrue(hot_path.exists())

    def test_stops_when_frigate_is_shutting_down(self):
        hot_path = self.add_recording("old", age_days=8)
        mover = self.mover()
        mover.stop_event.is_set.return_value = True

        mover.move_expired()

        self.assertTrue(hot_path.exists())


class TestColdStorageCleanup(ColdStorageTestCase):
    def test_emergency_cleanup_never_deletes_cold_recordings(self):
        cold_path = self.add_cold_recording("old", age_days=30)
        hot_path = self.add_recording("recent", age_days=1)
        maintainer = StorageMaintainer(self.config(), MagicMock())
        maintainer.camera_storage_stats = {"front_door": {"bandwidth": 4}}

        maintainer.reduce_storage_consumption()

        self.assertTrue(cold_path.exists())
        self.assertFalse(hot_path.exists())
        self.assertEqual([r.id for r in Recordings.select()], ["old"])

    def test_emergency_cleanup_spares_cold_when_hot_is_exhausted(self):
        cold_path = self.add_cold_recording("old", age_days=30)
        maintainer = StorageMaintainer(self.config(), MagicMock())
        maintainer.camera_storage_stats = {"front_door": {"bandwidth": 4}}

        maintainer.reduce_storage_consumption()

        self.assertTrue(cold_path.exists())
        self.assertEqual(Recordings.select().count(), 1)

    def test_usage_only_counts_the_recordings_disk(self):
        self.add_cold_recording("old", age_days=30)
        self.add_recording("recent", age_days=1, size=3)
        maintainer = StorageMaintainer(self.config(), MagicMock())

        self.assertEqual(maintainer.calculate_camera_usages()["front_door"]["usage"], 3)

    def test_retention_deletes_cold_recordings(self):
        cold_path = self.add_cold_recording("old", age_days=30)
        config = self.config(camera_record={"continuous": {"days": 20}})

        RecordingCleanup(config, MagicMock()).run_retention_pass()

        self.assertFalse(cold_path.exists())
        self.assertEqual(Recordings.select().count(), 0)
        self.assertTrue(os.path.isdir(self.cold))
        self.assertFalse(cold_path.parent.exists())

    def test_retention_keeps_records_while_cold_storage_is_offline(self):
        cold_path = self.add_cold_recording("old", age_days=30)
        config = self.config(camera_record={"continuous": {"days": 20}})
        self.unmount_cold()

        RecordingCleanup(config, MagicMock()).run_retention_pass()
        self.assertEqual(Recordings.select().count(), 1)

        self.remount_cold()
        RecordingCleanup(config, MagicMock()).run_retention_pass()
        self.assertEqual(Recordings.select().count(), 0)
        self.assertFalse(cold_path.exists())

    def test_retention_pass_moves_recordings(self):
        self.add_recording("old", age_days=8)
        stop_event = MagicMock()
        stop_event.is_set.return_value = False

        RecordingCleanup(self.config(), stop_event).run_retention_pass()

        self.assertTrue(self.stored_path("old").is_relative_to(self.cold))
        self.assertEqual(os.listdir(self.hot), [])

    def test_retention_retries_cold_recordings_it_could_not_delete(self):
        cold_path = self.add_cold_recording("old", age_days=30)
        config = self.config(camera_record={"continuous": {"days": 20}})

        with patch.object(Path, "unlink", side_effect=OSError("stale file handle")):
            RecordingCleanup(config, MagicMock()).run_retention_pass()
        self.assertEqual(Recordings.select().count(), 1)

        RecordingCleanup(config, MagicMock()).run_retention_pass()
        self.assertEqual(Recordings.select().count(), 0)
        self.assertFalse(cold_path.exists())

    def test_media_sync_keeps_records_when_the_share_returns_errors(self):
        self.add_cold_recording("old", age_days=30)
        stat = os.stat

        def failing_stat(path, *args, **kwargs):
            if str(path).endswith("old.mp4"):
                raise OSError("stale file handle")
            return stat(path, *args, **kwargs)

        with patch("os.stat", side_effect=failing_stat):
            sync_recordings(force=True)

        self.assertEqual(Recordings.select().count(), 1)

    def test_media_sync_keeps_records_while_cold_storage_is_offline(self):
        self.add_cold_recording("old", age_days=30)
        self.unmount_cold()

        sync_recordings(force=True)

        self.assertEqual(Recordings.select().count(), 1)

    def test_media_sync_drops_records_missing_from_mounted_cold_storage(self):
        self.add_cold_recording("old", age_days=30).unlink()

        sync_recordings(force=True)

        self.assertEqual(Recordings.select().count(), 0)


if __name__ == "__main__":
    unittest.main()
